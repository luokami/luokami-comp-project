"""历史通过记录补邮箱。免费官网后按配置查询；Serper 后调用 Apollo/Hunter 需显式开启。"""
import argparse
import sys

from server import config, proxy_runtime, store
from server.email_enrich import enrich_record, is_missing
from server.steps.broker_directory import BrokerCache


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=50, help="最多处理多少条")
    ap.add_argument("--min-conf", type=int, default=config.EMAIL_ENRICH_MIN_CONF)
    ap.add_argument("--dry-run", action="store_true", help="仅免费查询，不写入数据库")
    ap.add_argument("--free-only", action="store_true", help="仅免费查询，核实后写入")
    ap.add_argument("--allow-paid-fallback", action="store_true",
                    help="Serper 有效未命中后允许继续调用 Apollo/Hunter")
    args = ap.parse_args()
    if args.limit < 1 or not 0 <= args.min_conf <= 100:
        ap.error("limit 必须为正，min-conf 应在 0 到 100 之间")
    if not config.EMAIL_ENRICH_ENABLED:
        print("邮箱补全已关闭")
        return 2
    rows = store.list_records(conclusion="通过")
    todo = sorted((r for r in rows if is_missing(r.get("email")) and r.get("agent")),
                  key=lambda r: r["id"])[:args.limit]
    if todo and not proxy_runtime.check_once():
        print(proxy_runtime.status()["message"])
        return 2
    paid = not (args.dry_run or args.free_only) and bool(
        config.SERPER_API_KEY or config.APOLLO_API_KEY or config.HUNTER_API_KEY
    )
    print(f"待处理 {len(todo)} 条", "免费优先，缺失再付费" if paid else "仅免费",
          "演练，不写库" if args.dry_run else "")
    cache = BrokerCache(limit=max(64, len(todo)))
    hits = 0
    for row in todo:
        result = enrich_record(row, cache=cache, allow_paid=paid,
                               dry_run=args.dry_run, min_conf=args.min_conf,
                               allow_paid_fallback=args.allow_paid_fallback)
        hits += result["status"] == "hit"
        extra = f" phone={result['phone']}" if result.get("phone") else ""
        print(f"#{row['id']} {result['status']} {result.get('source', '')} {result.get('email', '')}{extra}")
    print(f"已核实 {hits} 条，未补全 {len(todo)-hits} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
