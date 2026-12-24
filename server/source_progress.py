"""任务内的数据源进度。只观察采集结果，不发请求或参与核查判定。"""
import re
from threading import Lock
from time import time


_DETAIL_STAGES = ("挂牌编号", "新建页面", "导航", "套间等待", "挂牌解析", "联系方式", "房源图片", "挂牌复核")
_DETAIL_ERRORS = ("编号缺失", "正文未就绪", "TimeoutError", "TargetClosedError", "KeyError",
                  "ValueError", "TypeError", "AttributeError", "Error", "其他异常")


def detail_exception(stage, exc):
    name = type(exc).__name__
    return {"detail_stage": stage, "detail_error": name if name in _DETAIL_ERRORS else "其他异常"}


def detail_issue(info):
    """仅记录可确认的错误类型，不把原始异常、会话网址或代理参数写入记录。"""
    code = info.get("http_status")
    if isinstance(code, int) and 400 <= code <= 599:
        return f"详情页 HTTP {code}"
    if info.get("network_failed"):
        return "详情页网络连接失败"
    if info.get("blocked"):
        return "详情页访问受限或需要验证"
    error = re.search(r"\bnet::(ERR_[A-Z_]+)\b", str(info.get("message", "")))
    if error:
        return f"详情页连接失败（{error[1]}）"
    if info.get("unverified_address"):
        if info.get("identity_conflict"):
            return "详情页挂牌或地址冲突，未采用"
        if info.get("message") in ("详情补抓超过时间预算，待重试", "详情补抓超过时间预算，保留为待重试"):
            return "详情补抓超过时间预算"
        if info.get("retryable") and info.get("detail_error") in ("正文未加载", "地址解析失败", "关键字段未稳定"):
            return f"详情页正文或地址未就绪（{info['detail_error']}）"
        return "详情页正文或地址未就绪" if info.get("retryable") else "详情页链接或地址未核实"
    stage, kind = info.get("detail_stage"), info.get("detail_error")
    if stage in _DETAIL_STAGES and kind in _DETAIL_ERRORS:
        return f"详情页{stage}（{kind}）"
    return "详情页访问或地址核验未完成"


class SourceProgress:
    def __init__(self):
        self._lock = Lock()
        self._city = ""
        self._rows = {}
        self._last_pass = 0

    def begin_city(self, city, labels):
        with self._lock:
            self._city = city
            for key, label in labels.items():
                row = self._rows.setdefault(key, dict(
                    name=label, candidates=0, dispatched=0, processed=0, approved=0, retry=0))
                row.update(listing="等待采集", listing_city=city, detail="", busy=0, reading=0,
                           page=0, issue="", list_issue="", detail_issue="",
                           list_retry_at=0, detail_retry_at=0, updated=0, skip_reason="", next_check_at=0)

    def snapshot(self):
        with self._lock:
            return dict(city=self._city, last_pass=self._last_pass,
                        rows={key: row.copy() for key, row in self._rows.items()})

    def note_verification(self, key, phase, info):
        """记住首次明确要求人工确认的位置，避免换城后误指向共享暂停的列表。"""
        if not isinstance(info, dict):
            return
        if not (info.get("auth_required") or info.get("requires_verification") or info.get("http_status") == 401):
            return
        with self._lock:
            if key in self._rows:
                self._rows[key].setdefault("manual_phase", phase)

    def list_finished(self, key):
        with self._lock:
            row = self._rows[key]
            if row["listing"] in ("读取中", "已读取", "等待采集"):
                row.update(listing="已读完" if row["page"] else "未读取", updated=time())

    def update(self, key, *, add=None, **fields):
        with self._lock:
            row = self._rows.get(key)
            if row is None:
                return
            if "issue" in fields:
                phase = "detail_issue" if "detail" in fields else "list_issue"
                row[phase] = fields.pop("issue")
            row.update(fields, updated=time())
            row["issue"] = "；".join(filter(None, (row["list_issue"], row["detail_issue"])))
            if add:
                for name, count in add.items():
                    row[name] += count
                if add.get("approved"):
                    self._last_pass = row["updated"]

    def cooling(self, key, phase, reason, seconds):
        if phase == "列表":
            self.update(key, listing="冷却中", list_issue=f"列表 {reason}，等待恢复",
                        list_retry_at=time() + seconds)
        else:
            self.update(key, detail="冷却中", detail_issue=f"详情 {reason}，等待恢复",
                        detail_retry_at=time() + seconds)

    def list_recovered(self, key):
        self.update(key, listing="读取中", list_issue="", list_retry_at=0)

    def source_recovered(self, key):
        with self._lock:
            row = self._rows.get(key)
            if row is None:
                return
            if row["listing"] == "冷却中":
                row.update(listing="等待采集", list_issue="", list_retry_at=0)
            if row["detail"] == "冷却中":
                row.update(detail="等待补抓", detail_issue="", detail_retry_at=0)
            row.update(issue="；".join(filter(None, (row["list_issue"], row["detail_issue"]))), updated=time())

    def list_issue(self, key, reason, blocked=False):
        # 仅展示短原因，避免把网址和浏览器异常整段送到状态面板。
        code = re.search(r"\bHTTP\s*(401|403|429)", reason)
        if blocked or code:
            self.update(key, listing="访问受限", issue="列表 " + (code[0] if code else "需要验证"), list_retry_at=0)
        else:
            self.update(key, listing="未完成", issue=re.sub(r"https?://\S+", "", reason)[:80], list_retry_at=0)

    def detail_result(self, key, info):
        self.note_verification(key, "详情", info)
        code = info.get("http_status")
        if info.get("blocked") or code in (401, 403, 429):
            status = "访问受限"
            issue = detail_issue(info)
        elif info.get("gone") or info.get("not_found"):
            status, issue = "已失效", "挂牌已失效"
        elif info.get("unverified_address") or info.get("status") == "fail" or not info.get("address"):
            status, issue = "未核实", detail_issue(info)
        else:
            status, issue = "已读取", ""
        self.update(key, detail=status, detail_issue=issue, detail_retry_at=0, add={"reading": -1})
