"""任务内的数据源进度。只观察采集结果，不发请求或参与核查判定。"""
import re
from threading import Lock
from time import time


def detail_issue(info):
    """仅记录可确认的错误类型，不把原始异常、会话网址或代理参数写入记录。"""
    code = info.get("http_status")
    if isinstance(code, int) and 400 <= code <= 599:
        return f"详情页 HTTP {code}"
    if info.get("blocked"):
        return "详情页访问受限或需要验证"
    error = re.search(r"\bnet::(ERR_[A-Z_]+)\b", str(info.get("message", "")))
    if error:
        return f"详情页连接失败（{error[1]}）"
    if info.get("unverified_address"):
        return "详情页正文或地址未就绪" if info.get("retryable") else "详情页链接或地址未核实"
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
                    name=label, candidates=0, processed=0, approved=0, retry=0))
                row.update(listing="等待采集", detail="", busy=0, reading=0,
                           page=0, issue="", updated=0)

    def snapshot(self):
        with self._lock:
            return dict(city=self._city, last_pass=self._last_pass,
                        rows={key: row.copy() for key, row in self._rows.items()})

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
            row.update(fields, updated=time())
            if add:
                for name, count in add.items():
                    row[name] += count
                if add.get("approved"):
                    self._last_pass = row["updated"]

    def list_issue(self, key, reason, blocked=False):
        # 仅展示短原因，避免把网址和浏览器异常整段送到状态面板。
        code = re.search(r"\bHTTP\s*(401|403|429)", reason)
        if blocked or code:
            self.update(key, listing="访问受限", issue="列表 " + (code[0] if code else "需要验证"))
        else:
            self.update(key, listing="未完成", issue=re.sub(r"https?://\S+", "", reason)[:80])

    def detail_result(self, key, info):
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
        self.update(key, detail=status, add={"reading": -1}, **({"issue": issue} if issue else {}))
