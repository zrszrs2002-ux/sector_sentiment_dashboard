"""One metadata scan or a foreground monitoring loop. Ctrl+C stops it."""
import argparse
from datetime import datetime
from time import monotonic, sleep

from filelock import Timeout
from pandas import Timestamp

from src.news_collector import fast_scan
from src.release_watch import check
from src.config import MONITOR_DB


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=int, default=0, help="Minutes between starts; 0 = once")
    parser.add_argument("--watch", action="store_true", help="Use per-feed cadence until stopped")
    parser.add_argument("--priority", action="store_true", help="Only check high-priority routes")
    args = parser.parse_args()
    if args.interval < 0 or args.watch and args.interval:
        parser.error("Use --watch or a non-negative --interval, not both.")
    if args.watch:
        print("按财经订阅优先级值守；无到期订阅时不联网。按 Ctrl+C 停止。", flush=True)
    reported = set()
    while True:
        start = monotonic()
        try:
            stats = fast_scan(scheduled=args.watch, priority_only=args.priority)
            if args.watch and not stats["feeds"]:
                sleep(5)
                continue
            message = (f"财经监测 · {stats['ok']}/{stats['feeds']} 路可用 · {stats['unchanged']} 路未变 · "
                       f"财经 {stats['kept']} 条 · 范围外 {stats['filtered']} 条 · 新增 {stats['new_observations']} 条订阅记录 · "
                       f"{stats['elapsed']} 秒")
            ok = stats["ok"] > 0
            if args.watch:
                try:
                    for slot in check(MONITOR_DB, Timestamp.now(tz="UTC")):
                        key = (slot["date"], slot["label"], slot["state"])
                        if slot["state"] in {"未见原件", "已收未预警"} and key not in reported:
                            print("[日程核对]", *key, flush=True)
                            reported.add(key)
                except Exception as exc:
                    print(f"日程核对未完成：{type(exc).__name__}", flush=True)
            if stats["alerts"] is None:
                message += " · 预警日志未完成"
            elif stats["alerts"]:
                message += f" · {len(stats['alerts'])} 条预警变化"
                for change, level, title in stats["alerts"][:10]:
                    headline = "".join(c for c in title[:150] if c.isprintable())
                    print(f"[{level} {change}] {headline}", flush=True)
        except Timeout:
            message, ok = "已有采集在运行，本轮跳过。", False
        except Exception as exc:
            message, ok = f"采集未完成：{type(exc).__name__}", False
        print(datetime.now().isoformat(timespec="seconds"), message, flush=True)
        if args.watch:
            sleep(5)
            continue
        if not args.interval:
            return 0 if ok else 1
        sleep(max(1, args.interval * 60 - (monotonic() - start)))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
