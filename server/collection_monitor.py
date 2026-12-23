"""Collection diagnostics only: counters and local alerts never decide admission."""
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
from threading import Lock
import time


class CollectionMonitor:
    def __init__(self, task_id, *, path=None, notify=None, clock=time.time):
        self.task_id = task_id
        self._path = Path(path) if path else None
        self._notify = notify
        self._clock = clock
        self._lock = Lock()
        self._flush_lock = Lock()
        self._sources = {}
        self._records = {}
        self._alerts = []
        self._alert_times = {}
        self._denials = Counter()
        self._last_activity = clock()
        self._last_save = 0
        self._write_errors = 0

    def alert(self, kind, source="", *, record_id=None):
        now = self._clock()
        key = (kind, source, record_id)
        with self._lock:
            if now - self._alert_times.get(key, -float("inf")) < 300:
                return
            self._alert_times[key] = now
            event = dict(time=now, kind=kind, source=source, record_id=record_id)
            self._alerts.append(event)
            self._alerts = self._alerts[-100:]
        if self._notify:
            try:
                self._notify(event)
            except Exception:
                pass

    def observe_request(self, event):
        source = event.get("source") or "unknown"
        stage = event.get("stage")
        error = event.get("error_kind") or ""
        alerts = []
        with self._lock:
            row = self._sources.setdefault(source, Counter())
            if not event.get("from_cache") and not event.get("cache_hit"):
                self._last_activity = self._clock()
            if stage == "source_read":
                if event.get("from_cache") or event.get("cache_hit"):
                    row["cache_hits"] += 1
                else:
                    row["source_read_operations"] += 1
                    row["successful_read_operations"] += event.get("outcome") == "success"
                    row["failed_read_operations"] += event.get("outcome") == "failure"
            elif stage == "photo_cache" and event.get("cache_hit"):
                row["photo_cache_hits"] += 1
                for key in ("origin_original", "origin_rendered"):
                    row["photo_" + key] += int(event.get(key) or 0)
            elif stage == "photo_request":
                row["photo_http_attempts"] += 1
                row["photo_http_200"] += event.get("http_status") == 200
                row["photo_attempt_failures"] += event.get("outcome") == "failure"
            elif stage == "photo_summary":
                for key in ("extracted_count", "request_count", "saved_count", "valid_count",
                            "cache_misses", "card_count", "missing_count", "local_count"):
                    row["photo_" + key] += int(event.get(key) or 0)
                if not event.get("valid_count") and event.get("outcome") != "cancelled":
                    alerts.append(("no_source_photos", source, event.get("record_id")))
            if error and stage != "photo_summary" and not event.get("from_cache"):
                row["error_" + error] += 1
            if stage in ("source_read", "photo_request") and not event.get("from_cache"):
                key = (source, stage)
                if error in ("forbidden403", "rate_limited429", "auth401", "proxy_auth407",
                             "proxy_connect_403", "verification_required", "auth_required", "blocked"):
                    self._denials[key] += 1
                    if self._denials[key] >= 3:
                        alerts.append(("repeated_access_denial", source, None))
                elif event.get("outcome") == "success":
                    self._denials[key] = 0
        for kind, origin, rid in alerts:
            self.alert(kind, origin, record_id=rid)
        self.flush()

    def record_final(self, row, *, source_photos, display_photos=None):
        if row.get("conclusion") == "核查中":
            return
        item = dict(source=row.get("source") or "unknown", conclusion=row.get("conclusion"),
                    source_photos=int(source_photos), display_photos=display_photos)
        with self._lock:
            self._records[row["id"]] = item
            self._last_activity = self._clock()
        if item["conclusion"] == "通过" and display_photos is not None and display_photos < 3:
            from .photo_policy import high_confidence_photo
            if not high_confidence_photo(row):
                self.alert("approved_below_three_images", item["source"], record_id=row["id"])
        self.flush()

    def check_idle(self, *, running=True, threshold=300):
        with self._lock:
            idle = self._clock() - self._last_activity
        if running and idle >= threshold:
            self.alert("no_completed_activity")
        self.flush()

    def snapshot(self):
        with self._lock:
            sources = {key: dict(value) for key, value in self._sources.items()}
            records = list(self._records.values())
            alerts = deepcopy(self._alerts)
            last_activity = self._last_activity
            write_errors = self._write_errors
        for item in records:
            counts = sources.setdefault(item["source"], {})
            def add(key, amount=1):
                counts[key] = counts.get(key, 0) + amount
            add("final_records")
            add({"通过": "approved", "不通过": "rejected", "待重试": "retry"}.get(
                item["conclusion"], "other_results"))
            if item["conclusion"] == "通过":
                add("approved_with_source_photos" if item["source_photos"] else "approved_without_source_photos")
                if item["display_photos"] is None:
                    add("approved_image_count_unknown")
                else:
                    add("approved_with_three_images" if item["display_photos"] >= 3 else "approved_below_three_images")
        totals = dict(sum((Counter(row) for row in sources.values()), Counter()))
        denominator = totals.get("final_records", 0)
        return dict(task_id=self.task_id, updated_at=self._clock(), last_activity=last_activity,
                    totals=totals, sources=sources, alerts=alerts, write_errors=write_errors,
                    approval_rate=totals.get("approved", 0) / denominator if denominator else None,
                    denominator="final_records; cached reads and HTTP attempts are separate")

    def flush(self, *, force=False):
        if self._path is None:
            return
        with self._flush_lock:
            self._flush(force=force)

    def _flush(self, *, force=False):
        now = self._clock()
        with self._lock:
            if not force and now - self._last_save < 10:
                return
            self._last_save = now
        temporary = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Separate temporary names avoid collisions with another flush or task.
            import uuid
            temporary = self._path.with_name(self._path.name + "." + uuid.uuid4().hex + ".tmp")
            temporary.write_text(json.dumps(self.snapshot(), ensure_ascii=False), encoding="utf-8")
            temporary.replace(self._path)
        except (OSError, TypeError, ValueError):
            with self._lock:
                self._write_errors += 1
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
