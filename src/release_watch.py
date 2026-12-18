"""An independent release checklist. Missing here means no matching official item, not a known non-event."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import re
from zoneinfo import ZoneInfo

import pandas as pd

from src.config import DATA_DIR
from src import monitor_store


CALENDAR = DATA_DIR / "release_watch.json"
GRACE = timedelta(minutes=10)


@lru_cache(maxsize=4)
def _parse(path, version):
    slots = []
    for item in json.loads(path.read_text(encoding="utf-8")):
        zone = ZoneInfo(item["zone"])
        pattern = re.compile(item["pattern"], re.I)
        for date in item["dates"]:
            # Date-only meetings have no assumed announcement minute or latency SLA.
            stamp = datetime.fromisoformat(date + "T" + (item["clock"] or "00:00")).replace(tzinfo=zone)
            slots.append(dict(label=item["label"], date=date, time=stamp, timed=bool(item["clock"]),
                              deadline=stamp+GRACE if item["clock"] else stamp+timedelta(days=1),
                              sources=(item["source"], *item.get("alternates", [])), pattern=pattern, url=item["url"]))
    return sorted(slots, key=lambda s: s["time"])


def schedule(path=CALENDAR):
    return _parse(path, path.stat().st_mtime_ns)


def hot_sources(now):
    """Temporarily advance the public source while a known release is due."""
    hot = set()
    try:
        slots = schedule()
    except (OSError, ValueError, KeyError, re.error):
        # Calendar maintenance must not take down ordinary captures.
        return hot
    for slot in slots:
        if slot["timed"] and -timedelta(minutes=5) <= now-slot["time"] <= timedelta(minutes=30):
            hot.update(slot["sources"])
    return hot


def reconcile(slots, reports, alerts, end):
    receipts = {}
    for alert in alerts:
        detected = pd.Timestamp(alert["detected"])
        if detected > end:
            continue
        for item in json.loads(alert["evidence"]):
            receipts[item] = min(detected, receipts.get(item, detected))
    by_source = {}
    for row in reports:
        by_source.setdefault(row["source"], []).append(row)
    result = []
    for slot in slots:
        if not end-timedelta(days=30) <= slot["time"] <= end+timedelta(days=35):
            continue
        found = []
        for source in slot["sources"]:
            for row in by_source.get(source, []):
                stamp = pd.Timestamp(row["published_at"])
                observed = pd.Timestamp(row["collected_at"])
                if stamp > end or observed > end or (row.get("time_parse_error") and
                                                       not row["time_parse_error"].startswith("precision:")):
                    continue
                if stamp.tz_convert(slot["time"].tzinfo).date() != slot["time"].date():
                    continue
                if slot["pattern"].search(row["title"]):
                    found.append((observed, row))
        first, document = min(found, key=lambda v: v[0]) if found else (None, {})
        logged = min((receipts[r["article_id"]] for _, r in found if r["article_id"] in receipts), default=None)
        if logged:
            state = "迟报" if logged > slot["deadline"] else "已预警"
        elif first:
            state = "已收未预警"
        elif end < slot["time"]:
            state = "待发布"
        elif end <= slot["deadline"]:
            state = "等待原件"
        else:
            state = "未见原件"
        result.append(dict(label=slot["label"], date=slot["date"], expected=slot["time"].astimezone(timezone.utc),
                           timed=slot["timed"], state=state, observed=first, detected=logged,
                           source=slot["sources"][0], link=document.get("url", slot["url"])))
    return result


def check(path, end):
    records = monitor_store.recent(path, end)
    alerts = monitor_store.alert_history(path, end, 30*24)
    return reconcile(schedule(), records.to_dict("records"), alerts, end)


def report():
    from src.config import MONITOR_DB
    now = pd.Timestamp.now(tz="UTC")
    rows = check(MONITOR_DB, now)
    for r in rows:
        print(r["date"], r["label"], r["state"], r["source"], r["link"])
    return int(any(r["state"] in {"未见原件", "已收未预警"} for r in rows))


if __name__ == "__main__":
    raise SystemExit(report())
