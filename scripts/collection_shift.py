"""按本机采集服务返回的任务 ID 调度本次夜间采集，不控制其他任务。"""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
import uuid

import httpx


LOCAL = timezone(timedelta(hours=8))


def stamp(ts):
    return datetime.fromtimestamp(ts, LOCAL).isoformat(timespec="seconds")


def report(event, **values):
    print(json.dumps(dict(at=stamp(time.time()), event=event, **values), ensure_ascii=False), flush=True)


class LocalService:
    def __init__(self, client):
        self.client = client

    def status(self):
        return self.client.get("status").raise_for_status().json()

    def start(self, params):
        # 避免重复 POST。若响应丢失，只认启动前已核实空闲且参数相符的本轮任务。
        if self.status()["task_running"]:
            raise RuntimeError("已有其他采集任务")
        for path in ("address-evidence/status", "photo-backfill-status", "history/correct-addresses/status",
                     "email-enrich/status"):
            if self.client.get(path).raise_for_status().json()["running"]:
                raise RuntimeError("已有其他辅助任务")
        try:
            return self.client.post("tasks", json=params).raise_for_status().json()["task_id"]
        except httpx.TransportError:
            state = self.status()
            if state.get("schedule_id") == params["schedule_id"] and state["task_running"]:
                return state["task_id"]
            raise

    def result(self, tid):
        done = False
        with self.client.stream("GET", f"tasks/{tid}/events", timeout=20) as stream:
            stream.raise_for_status()
            for line in stream.iter_lines():
                if line == "event: done":
                    done = True
                elif done and line.startswith("data: "):
                    return json.loads(line[6:])
        raise RuntimeError("任务收尾事件缺失")


def run(service, params, cutoff, *, first_end=None, now=time.time, sleep=time.sleep, log=report):
    cities = list(params["cities"])
    remaining = params["target"]
    recovery_group = uuid.uuid4().hex
    for part in (1, 2, 3):
        if remaining <= 0 or now() >= cutoff:
            break
        start = now()
        end = min(cutoff, start + 7200) if part < 3 else cutoff
        if part == 1 and first_end is not None:
            end = min(cutoff, first_end)
        log("window", part=part, until=stamp(end), target=remaining)
        while now() < end and remaining > 0:
            tid = service.start(dict(params, target=remaining, cities=cities, stop_at=end,
                                     schedule_id=uuid.uuid4().hex, recovery_group=recovery_group))
            log("start", part=part, task_id=tid, city=cities[0], until=stamp(end), target=remaining)
            while True:
                try:
                    state = service.status()
                    if not state["task_running"] or state["task_id"] != tid:
                        break
                except httpx.TransportError as exc:
                    log("service_unavailable", error=type(exc).__name__)
                    sleep(3)
                    continue
                left = end - now()
                sleep(2 if left <= 0 else min(10, left))
            result = service.result(tid)
            remaining -= result["approved"]
            log("finished", task_id=tid, approved=result["approved"], remaining=remaining,
                processed=result["processed"], city=result["city_name"])
            if result["stopped"] and not result["deadline_stopped"]:
                log("manual_stop")
                return
            if remaining <= 0 or now() >= cutoff:
                break
            index = max(0, result["city_index"] - 1)
            cities = cities[index:] + cities[:index]
            if result["deadline_stopped"]:
                break
            if result.get("pause_reason"):
                log("source_pause", reason=result["pause_reason"])
                sleep(max(0, end - now()))
                break
            # 网络预检失败、所有源暂时受限或已遍历完成，避免立即重复请求。
            sleep(min(300, max(0, end - now())))
        if part < 3 and remaining > 0 and now() < cutoff:
            # 重载在首段结束后才完成时，不重新计算已经过去的休息时间。
            rest_start = end if part == 1 and first_end is not None and start >= end else now()
            resume = min(cutoff, rest_start + 1800)
            log("rest", until=stamp(resume))
            sleep(max(0, resume - now()))
    log("complete", approved=params["target"] - remaining)


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("plan", type=Path)
    parser.add_argument("--until", type=datetime.fromisoformat, required=True)
    parser.add_argument("--first-end", type=datetime.fromisoformat, help="续接首段原截止时间（含时区）")
    args = parser.parse_args(argv)
    if args.until.tzinfo is None or (args.first_end is not None and args.first_end.tzinfo is None):
        parser.error("请使用明确时区")
    return args


if __name__ == "__main__":
    args = parse_args()
    saved = json.loads(args.plan.read_bytes())["params"]
    with httpx.Client(base_url="http://127.0.0.1:8000/api/", trust_env=False, timeout=5) as api:
        run(LocalService(api), saved, args.until.timestamp(),
            first_end=args.first_end.timestamp() if args.first_end is not None else None)
