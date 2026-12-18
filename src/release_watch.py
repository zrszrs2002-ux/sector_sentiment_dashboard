"""An independent release checklist. Missing here means no matching official item, not a known non-event."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import re
from zoneinfo import ZoneInfo

import pandas as pd

from src.config import DATA_DIR
from src import macro_data, monitor_store


CALENDAR = DATA_DIR / "release_watch.json"
GRACE = timedelta(minutes=10)
RAPID_MEDIA = macro_data.RAPID_MEDIA
GAPS = {"未见原件", "已收未预警", "数值待核"}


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
                              period=item.get("periods", {}).get(date),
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
            if slot["sources"][0] in macro_data.INDICATORS:
                hot.update(RAPID_MEDIA)
        if slot["sources"][0] in macro_data.INDICATORS and timedelta() <= now-slot["time"] <= timedelta(hours=2):
            hot.update(macro_data.PROVIDERS)
    return hot


def release_window(now):
    """Seconds since the nearest timed release; no network or inference here."""
    try:
        offsets = [(now - s["time"]).total_seconds() for s in schedule() if s["timed"]]
    except (OSError, KeyError, ValueError, re.error):
        return None
    return min(offsets, key=abs) if offsets else None


def idle_delay():
    """Wake at the release boundary instead of waiting for the next five-second tick."""
    offset = release_window(datetime.now(timezone.utc))
    return max(0.1, -offset) if offset is not None and -5 < offset < 0 else 5


def release_due(source, now, last, ordinary, hot, offset):
    """No pre-release fetch may consume the first post-embargo check."""
    if offset is None or source not in hot:
        return ordinary
    release = now - offset
    if source == macro_data.BLS:
        # Budgeted snapshots. This API is not a guaranteed first-print wire.
        targets = [release+s for s in (0, 300, 1800, 7200) if release+s <= now]
        return min(ordinary, max(targets)) if targets and last < max(targets) else ordinary
    if 0 <= offset <= 1800 and last < release:
        return release
    if source == macro_data.FRED or source in RAPID_MEDIA or source in macro_data.INDICATORS:
        if -300 <= offset < 0:
            return min(ordinary,last+60) if offset < -45 else release
        if 0 <= offset <= 7200:
            return release if last < release else min(ordinary, last + (60 if offset < 900 else 180))
    return min(ordinary, last + 75)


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
        us = slot["sources"][0] in macro_data.INDICATORS
        for source in slot["sources"]:
            for row in by_source.get(source, []):
                stamp = pd.Timestamp(row["published_at"])
                observed = pd.Timestamp(row["collected_at"])
                if stamp > end or observed > end or (row.get("time_parse_error") and
                                                       not row["time_parse_error"].startswith("precision:")):
                    continue
                if stamp.tz_convert(slot["time"].tzinfo).date() != slot["time"].date():
                    continue
                if slot["timed"] and observed < slot["time"]:
                    continue
                if us and not macro_data.primary_match(row, slot, end):
                    continue
                if slot["pattern"].search(row["title"]):
                    found.append((observed, row))
        primary_at, primary = min(found, key=lambda pair:pair[0]) if found else (None, {})
        original = bool(primary)
        series = {}
        flash = None
        if us:
            flash = min((pd.Timestamp(r["collected_at"]) for name in RAPID_MEDIA for r in by_source.get(name, [])
                         if r.get("macro_key") == macro_data.slot_key(slot)
                         and slot["time"] <= pd.Timestamp(r["published_at"]) <= pd.Timestamp(r["collected_at"]) <= end),
                        default=None)
            for provider in macro_data.PROVIDERS:
                for row in by_source.get(provider, []):
                    observed = pd.Timestamp(row["collected_at"])
                    if not slot["time"] <= observed <= end or pd.Timestamp(row["published_at"]) != slot["time"]:
                        continue
                    if not macro_data.matches_slot(row, slot, end):
                        continue
                    found.append((observed, row))
                    if provider not in series or observed >= series[provider][0]:
                        series[provider] = observed, row
        first, document = min(found, key=lambda v: v[0]) if found else (None, {})
        logged = min((receipts[r["article_id"]] for observed, r in found
                      if r["article_id"] in receipts and receipts[r["article_id"]] >= observed), default=None)
        values = [row["macro"] for _, row in series.values()]
        conflict = len({(m["level"], m["previous"]) for m in values}) > 1
        if conflict:
            state = "数值待核"
        elif logged and not original:
            state = "权威数据补位"
        elif logged:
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
                           source=slot["sources"][0], link=(primary or document).get("url", slot["url"]),
                           period=macro_data.period_of(slot) if us else "", original=original,
                           original_url=macro_data.official_url(slot) if us else slot["url"],
                           channels=list(series), values=values, flash=flash, primary_at=primary_at,
                           series_times={key: v[0] for key, v in series.items()},
                           late=bool(logged and logged > slot["deadline"])))
    return result


def check(path, end):
    records = monitor_store.recent(path, end)
    alerts = monitor_store.alert_history(path, end, 30*24)
    return reconcile(schedule(), records.to_dict("records"), alerts, end)


def report():
    import argparse
    from src.config import MONITOR_DB
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-original", action="store_true", help="Treat series-only coverage as incomplete")
    args = parser.parse_args()
    now = pd.Timestamp.now(tz="UTC")
    rows = check(MONITOR_DB, now)
    for r in rows:
        print(r["date"], r["label"], r["state"], "迟到" if r["late"] and r["state"] != "迟报" else "",
              " / ".join(r["channels"]) or r["source"], r["link"])
        for m in r["values"]:
            print(" ", m["period"], m["series"], m["value"], m["supplement"])
    return int(any(r["state"] in GAPS or (args.require_original and r["state"] == "权威数据补位") for r in rows))


if __name__ == "__main__":
    raise SystemExit(report())
