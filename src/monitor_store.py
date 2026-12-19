"""Durable observation inbox. Polling never needs to read or rewrite the CSV archive."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pandas as pd

from src.finance_scope import relevant
from src.major_events import material_hit, material_phase
from src.preprocessing import format_utc_datetime


@dataclass
class FeedResult:
    records: list[dict] = field(default_factory=list)
    error: str = ""
    status: int = 0
    received: int = 0
    invalid: int = 0
    filtered: int = 0
    truncated: int = 0
    elapsed_ms: int = 0
    etag: str = ""
    modified: str = ""
    retry_at: int = 0
    empty_market: bool = False
    newest: str = ""
    oldest: str = ""

    @property
    def ok(self):
        return bool(self.records) or self.status == 304 or self.empty_market or (self.filtered > 0 and not self.error)

    def __iter__(self):  # Legacy callers unpack fetch_feed into (records, error).
        return iter((self.records, self.error or None))


def feed_key(config):
    return sha256(f"{config.source}\0{config.url}".encode()).hexdigest()


def connect(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def initialize(path: Path) -> dict:
    with closing(connect(path)) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS inbox (
                id INTEGER PRIMARY KEY, article_id TEXT NOT NULL, feed TEXT NOT NULL,
                published TEXT NOT NULL, observed TEXT NOT NULL, payload TEXT NOT NULL,
                pending INTEGER NOT NULL, UNIQUE(article_id, feed)
            );
            CREATE INDEX IF NOT EXISTS by_time ON inbox(published);
            CREATE INDEX IF NOT EXISTS macro_by_time ON inbox(published,observed)
                WHERE instr(payload,'"macro_key"') > 0;
            CREATE INDEX IF NOT EXISTS waiting ON inbox(id) WHERE pending=1;
            CREATE TABLE IF NOT EXISTS feeds (
                feed TEXT PRIMARY KEY, etag TEXT, modified TEXT, retry_at INTEGER,
                last_ok TEXT, newest TEXT, streak INTEGER
            );
            CREATE TABLE IF NOT EXISTS polls (
                id INTEGER PRIMARY KEY, finished TEXT, mode TEXT, elapsed REAL
            );
            CREATE TABLE IF NOT EXISTS samples (
                poll INTEGER, source TEXT, ticker TEXT, channel TEXT, status INTEGER,
                ok INTEGER, error TEXT, received INTEGER, kept INTEGER, invalid INTEGER,
                truncated INTEGER, added INTEGER, elapsed_ms INTEGER, last_ok TEXT,
                newest TEXT, streak INTEGER, filtered INTEGER
            );
            CREATE INDEX IF NOT EXISTS by_poll ON samples(poll);
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY, detected TEXT NOT NULL, thread TEXT NOT NULL,
                change TEXT NOT NULL, priority TEXT NOT NULL, title TEXT, link TEXT,
                reasons TEXT, evidence TEXT, support INTEGER
            );
            CREATE INDEX IF NOT EXISTS alert_history ON alerts(thread,id);
            CREATE INDEX IF NOT EXISTS alert_time ON alerts(detected);
            CREATE TABLE IF NOT EXISTS imports (name TEXT PRIMARY KEY, kept INTEGER);
            CREATE TABLE IF NOT EXISTS capture_clock (
                feed TEXT PRIMARY KEY, checked REAL NOT NULL, due REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS spans (
                poll INTEGER, source TEXT, ticker TEXT, oldest TEXT, potential_gap INTEGER,
                PRIMARY KEY(poll,source,ticker)
            );
            CREATE TABLE IF NOT EXISTS alert_times (
                alert INTEGER PRIMARY KEY, published TEXT, observed TEXT, logged TEXT, precise INTEGER
            );
            CREATE TABLE IF NOT EXISTS alert_checks (
                poll INTEGER PRIMARY KEY, status TEXT NOT NULL, changes INTEGER
            );
            CREATE TABLE IF NOT EXISTS scan_cycles (poll INTEGER PRIMARY KEY, first_poll INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS macro_heads (
                feed TEXT, slot TEXT, signature TEXT, article_id TEXT, version INTEGER,
                PRIMARY KEY(feed,slot)
            );
            CREATE TABLE IF NOT EXISTS api_budget (attempt REAL PRIMARY KEY);
            CREATE INDEX IF NOT EXISTS samples_by_source ON samples(source,ticker,poll DESC);
        """)
        return {row["feed"]: dict(row) for row in db.execute("SELECT * FROM feeds")}


def import_finance_history(path: Path, configs):
    """Seed only eligible observations, never old alerts, validators, stats or review state."""
    legacy = path.with_name("observations.sqlite")
    if path.name != "finance.sqlite" or not legacy.is_file():
        return
    lookup = {(c.source, c.ticker): c for c in configs}
    with closing(connect(path)) as db, db:
        if db.execute("SELECT 1 FROM imports WHERE name='finance-v1'").fetchone():
            return
        kept = 0
        with closing(sqlite3.connect(legacy.resolve().as_uri() + "?mode=ro", uri=True)) as old:
            for payload, pending in old.execute("SELECT payload,pending FROM inbox ORDER BY id"):
                row = json.loads(payload)
                config = lookup.get((row["source"], row.get("tickers", "")))
                if config is None or not relevant(row):
                    continue
                row.update(channel=config.channel, monitor_only=config.monitor_only)
                kept += db.execute(
                    "INSERT OR IGNORE INTO inbox(article_id,feed,published,observed,payload,pending) VALUES(?,?,?,?,?,?)",
                    (row["article_id"], feed_key(config), row["published_at"], row["collected_at"],
                     json.dumps(row, ensure_ascii=False), int(pending and not config.monitor_only)),
                ).rowcount
        db.execute("INSERT INTO imports VALUES ('finance-v1',?)", (kept,))


# Intentionally no body text, model outputs, credentials, feed URLs or HTTP error messages.
FIELDS = ("article_id", "source", "publisher", "title", "summary", "url", "published_at",
          "collected_at", "time_parse_error", "language", "tickers", "companies", "sector", "source_weight")


def select_due(path, configs, states, now, scheduled):
    """Called under the same capture lock by the foreground loop and manual callers."""
    from src.release_watch import hot_sources, release_due, release_window
    from src.macro_data import NEW_YORK
    instant = datetime.fromtimestamp(now, UTC)
    hot = hot_sources(instant) if scheduled else set()
    offset = release_window(instant) if scheduled else None
    ny = instant.astimezone(NEW_YORK)
    trading_window = ny.weekday() < 5 and 9*60+20 <= ny.hour*60+ny.minute <= 16*60+10
    selected = []
    with closing(connect(path)) as db, db:
        clocks = {r["feed"]: r for r in db.execute("SELECT * FROM capture_clock")}
        for config in configs:
            key = feed_key(config)
            last = clocks.get(key)
            due = last["due"] if last else 0
            if last and config.source in hot:
                due = release_due(config.source, now, last["checked"], due, hot, offset)
            if scheduled and last and config.ticker and trading_window:
                due = min(due, last["checked"]+300)
            if offset is not None and -40 <= offset < 0 and config.adapter != "halt":
                # Don't enter a slow poll immediately before a timed release.
                continue
            if scheduled and (now < due or states.get(key, {}).get("retry_at", 0) > now):
                continue
            if config.adapter == "bls_api":
                if states.get(key, {}).get("retry_at", 0) > now:
                    continue
                db.execute("DELETE FROM api_budget WHERE attempt <= ?", (now-86400,))
                count, latest = db.execute("SELECT count(*),max(attempt) FROM api_budget").fetchone()
                # Include failed attempts and manual scans. Reserve before sending.
                if count >= 20 or (latest is not None and now-latest < 60):
                    continue
                db.execute("INSERT INTO api_budget VALUES(?)", (now,))
            if config.adapter == "fred" and last and now - last["checked"] < 60:
                continue
            if config.adapter == "halt":
                # Nasdaq limits this feed to once per minute, including manual refresh.
                if last and now - last["checked"] < 60:
                    continue
                db.execute("INSERT OR REPLACE INTO capture_clock VALUES(?,?,?)", (key, now, now+60))
            selected.append(config)
    return selected


def _series_version(db, key, item, facts):
    """Keep revisions (including a reversion) without duplicating identical polls."""
    slot = facts["slot"]
    signature = sha256(json.dumps(facts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    prior = db.execute("SELECT * FROM macro_heads WHERE feed=? AND slot=?", (key,slot)).fetchone()
    if prior and prior["signature"] == signature:
        item["article_id"] = prior["article_id"]
    else:
        version = prior["version"] + 1 if prior else 1
        if version > 1:
            item["article_id"] += f"-v{version}"
        db.execute("INSERT OR REPLACE INTO macro_heads VALUES(?,?,?,?,?)",
                   (key,slot,signature,item["article_id"],version))
    item.update(macro=facts, macro_key=slot, monitor_only=True,
                macro_pair=f"{facts['level']}|{facts['previous']}")


def _preserve_revision(db, item, key):
    """An issuer can replace a synopsis under the same headline and URL.

    Keep material changes as monitor-only evidence. They are not additional
    publishers, and must not silently change archived inputs to the model.
    """
    summary = item["summary"][:600]
    if not summary or item["source"].startswith("Google News") or item["channel"] == "community":
        return
    phase = material_phase(summary, "")
    category, _ = material_hit(summary)
    if not category and phase != "否认/更正":
        return
    prior = db.execute("SELECT payload FROM inbox WHERE article_id=? AND feed=?",
                       (item["article_id"], key)).fetchone()
    if not prior:
        return
    earlier = json.loads(prior[0])["summary"][:600]
    as_text = " ".join(summary.casefold().split())
    if as_text == " ".join(earlier.casefold().split()):
        return
    item["article_id"] += "-rev-" + sha256(as_text.encode()).hexdigest()[:12]
    item["monitor_only"] = True


def record_poll(path: Path, configs, results, states, mode, elapsed, *, first_poll=None):
    """One transaction for evidence, cursor and diagnostics. No 304 before a durable 200."""
    finished = datetime.now(UTC).isoformat(timespec="microseconds")
    added = 0
    with closing(connect(path)) as db, db:
        poll = db.execute("INSERT INTO polls(finished,mode,elapsed) VALUES(?,?,?)",
                          (finished, mode, round(elapsed, 3))).lastrowid
        db.execute("INSERT INTO scan_cycles VALUES(?,?)", (poll, first_poll or poll))
        for config, result in zip(configs, results, strict=True):
            key = feed_key(config)
            previous = states.get(key, {})
            rows = []
            for record in result.records:
                item = {k: str(record.get(k) or "") for k in FIELDS}
                for name in ("published_at", "collected_at"):
                    if item[name] and not item[name].endswith("+00:00"):
                        item[name] = format_utc_datetime(item[name])
                item.update(channel=config.channel, monitor_only=config.monitor_only)
                if config.adapter in {"bls_api", "fred"}:
                    _series_version(db, key, item, record["macro"])
                else:
                    if record.get("macro_key"):
                        item["macro_key"] = record["macro_key"]
                    _preserve_revision(db, item, key)
                rows.append((item["article_id"], key, item["published_at"], item["collected_at"],
                             json.dumps(item, ensure_ascii=False), int(not item["monitor_only"])))
            count = db.executemany(
                "INSERT OR IGNORE INTO inbox(article_id,feed,published,observed,payload,pending) VALUES(?,?,?,?,?,?)",
                rows,
            ).rowcount
            added += count
            last_ok = finished if result.ok else previous.get("last_ok", "")
            known = [r["published_at"] for r in result.records if not r.get("time_parse_error")
                     or r["time_parse_error"].startswith("precision:")]
            newest = result.newest or max(known, default=previous.get("newest", ""))
            if result.empty_market:
                newest = ""
            oldest = result.oldest or min(known, default="")
            # Detect a potentially rolled-over feed, not a proven count of missed stories.
            gap = bool(oldest and previous.get("newest") and oldest > previous["newest"] and
                       result.received >= 5 and result.status != 304)
            db.execute("INSERT INTO spans VALUES(?,?,?,?,?)",
                       (poll,config.source,config.ticker,oldest,gap))
            if result.error != "cooldown":
                checked = datetime.fromisoformat(finished).timestamp()
                delay = config.interval_seconds
                if gap or result.truncated:
                    delay = max(75, delay // 2)
                if (result.oldest and result.newest and result.received >= 5 and config.adapter == "rss"
                        and config.interval_seconds >= 120):
                    span = datetime.fromisoformat(result.newest) - datetime.fromisoformat(result.oldest)
                    if span.total_seconds() > 0:
                        # Leave overlap for bursts and a missed check even when the
                        # publisher silently limits its feed to the last few items.
                        delay = min(delay, max(75, int(span.total_seconds()/3)))
                if result.error in {"ConnectTimeout", "ReadTimeout", "ConnectionError"}:
                    delay = min(3600, delay * 2**min(previous.get("streak", 0), 2))
                db.execute("INSERT OR REPLACE INTO capture_clock VALUES(?,?,?)",
                           (key, checked, max(checked + delay, result.retry_at)))
            streak = 0 if result.ok else previous.get("streak", 0) + int(result.error != "cooldown")
            etag, modified = (result.etag, result.modified) if rows or result.filtered else (
                previous.get("etag", ""), previous.get("modified", ""))
            db.execute("INSERT OR REPLACE INTO feeds VALUES(?,?,?,?,?,?,?)",
                       (key, etag, modified, result.retry_at, last_ok, newest, streak))
            db.execute("INSERT INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                poll, config.source, config.ticker, config.channel, result.status, result.ok,
                result.error, result.received, len(rows), result.invalid, result.truncated, count,
                result.elapsed_ms, last_ok, newest, streak, result.filtered))
        # Keep 1,000 diagnostic samples per subscription, not 1,000 copies of the articles.
        db.execute("DELETE FROM samples WHERE poll<=?", (poll - 1000,))
        db.execute("DELETE FROM spans WHERE poll<=?", (poll - 1000,))
        db.execute("DELETE FROM alert_checks WHERE poll<=?", (poll - 1000,))
        db.execute("DELETE FROM scan_cycles WHERE poll<=?", (poll - 1000,))
        db.execute("DELETE FROM polls WHERE id<=?", (poll - 1000,))
    return added


def log_alert_check(path, poll, changes):
    with closing(connect(path)) as db, db:
        db.execute("INSERT OR REPLACE INTO alert_checks VALUES(?,?,?)",
                   (poll, "failed" if changes is None else "ok", None if changes is None else len(changes)))


def latest_poll(path):
    with closing(connect(path)) as db:
        return dict(db.execute("SELECT * FROM polls ORDER BY id DESC LIMIT 1").fetchone())


def coverage(path: Path, end, configs):
    """Last sample per currently configured route as of cutoff, not just the fastest lane."""
    if not path.is_file():
        return pd.DataFrame()
    end = pd.Timestamp(end).tz_convert("UTC")
    cutoff = end.isoformat(timespec="microseconds")
    with closing(connect(path)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "samples" not in tables:
            return pd.DataFrame()
        rows = db.execute("""SELECT s.*, p.finished, p.mode FROM samples s JOIN polls p ON p.id=s.poll
            JOIN (SELECT source, ticker, MAX(poll) AS latest FROM samples
                  WHERE poll IN (SELECT id FROM polls WHERE finished<=?) GROUP BY source,ticker) last
              ON last.source=s.source AND last.ticker=s.ticker AND s.poll=last.latest""", (cutoff,))
        latest = {(r["source"],r["ticker"]): dict(r) for r in rows}
        gaps = set()
        if "spans" in tables:
            gaps = {(r[0],r[1],r[2]) for r in db.execute(
                "SELECT poll,source,ticker FROM spans WHERE potential_gap=1")}
    out = []
    for config in configs:
        sample = latest.get((config.source,config.ticker), {})
        newest = pd.to_datetime(sample.get("newest",""), errors="coerce", utc=True)
        last = pd.to_datetime(sample.get("finished",""), errors="coerce", utc=True)
        gap = (sample.get("poll"),config.source,config.ticker) in gaps
        age = (end-newest).total_seconds()/3600 if not pd.isna(newest) else None
        overdue = pd.isna(last) or (end-last).total_seconds() > config.interval_seconds*2
        if not sample:
            state = "尚未检查"
        elif not sample["ok"]:
            state = sample["error"] or "失败"
        elif sample["error"]:
            state = sample["error"]
        elif sample["truncated"] or gap:
            state = "截断" if sample["truncated"] else "可能滚出"
        elif age is not None and age < -0.25:
            state = "未来时间"
        elif age is not None and age > config.stale_hours:
            state = "内容滞后"
        elif age is None and config.adapter != "halt" and not config.adapter.startswith("cninfo"):
            state = "无有效时间"
        elif overdue:
            state = "巡检超期"
        else:
            state = "正常"
        out.append(dict(source=config.source, ticker=config.ticker, publisher=config.publisher or config.source,
                        channel=config.channel, cadence=config.interval_seconds, checked=last, newest=newest,
                        age_hours=age, overdue=overdue, state=state, ok=bool(sample.get("ok"))))
    return pd.DataFrame(out)


def pending_records(path: Path):
    """Return an ordered, restartable handoff for the English pipeline."""
    result = []
    watermark = 0
    with closing(connect(path)) as db:
        for watermark, payload in db.execute("SELECT id,payload FROM inbox WHERE pending=1 ORDER BY id"):
            item = json.loads(payload)
            item.update(content=item["summary"], content_level="summary", rescored="False",
                        is_duplicate="False", dedup_factor="1.0")
            result.append(item)
    return watermark, result


def delivered(path: Path, watermark: int):
    # A poll finishing while the CSV writer is busy must remain pending.
    if watermark:
        with closing(connect(path)) as db, db:
            db.execute("UPDATE inbox SET pending=0 WHERE pending=1 AND id<=?", (watermark,))


def recent(path: Path, end: pd.Timestamp, days: int = 30, *, macro_only=False) -> pd.DataFrame:
    if not path.is_file():
        return pd.DataFrame()
    end = pd.Timestamp(end).tz_convert("UTC")
    start = (end - pd.Timedelta(days=days)).isoformat(timespec="seconds")
    cutoff = end.isoformat(timespec="seconds")
    with closing(connect(path)) as db:
        sql = "SELECT payload FROM inbox WHERE published>? AND published<=? AND observed<=?"
        if macro_only:
            sql += """ AND instr(payload,'"macro_key"') > 0"""
        rows = db.execute(sql + " ORDER BY id", (start, cutoff, cutoff))
        # Some official feeds alternate http/https across responses. Do not
        # reopen an alert, reset latency or count a new report for that alone.
        # Keep the first observed ID and preserve both raw observations for audit.
        records, seen = [], set()
        for payload, in rows:
            item = json.loads(payload)
            if item.get("channel") == "official" and not item.get("macro"):
                key = (item["source"], item["url"].partition("://")[2], item["published_at"],
                       item["title"], item["summary"])
                if key in seen:
                    continue
                seen.add(key)
            records.append(item)
        return pd.DataFrame.from_records(records)


def poll_times(path: Path):
    if not path.is_file():
        return []
    with closing(connect(path)) as db:
        return [row[0] for row in db.execute("SELECT finished FROM polls ORDER BY id DESC LIMIT 1000")]


def health(path: Path, end: pd.Timestamp):
    """Show only polls completed by this clock, not today's health on a replay."""
    if not path.is_file():
        return {}, pd.DataFrame()
    end = pd.Timestamp(end).tz_convert("UTC")
    with closing(connect(path)) as db:
        row = db.execute("SELECT * FROM polls WHERE finished<=? ORDER BY id DESC LIMIT 1",
                         (end.isoformat(timespec="microseconds"),)).fetchone()
        if not row:
            return {}, pd.DataFrame()
        first = row["id"]
        status = "unknown"
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_cycles'").fetchone():
            cycle = db.execute("SELECT first_poll FROM scan_cycles WHERE poll=?", (row["id"],)).fetchone()
            if cycle:
                first = cycle[0]
                checks = [r[0] for r in db.execute(
                    "SELECT status FROM alert_checks WHERE poll BETWEEN ? AND ?", (first, row["id"]))]
                status = "failed" if "failed" in checks else "ok" if checks else "unavailable"
        previous = db.execute("""SELECT finished FROM polls WHERE id<? AND EXISTS
            (SELECT 1 FROM samples WHERE poll=polls.id AND ok=1) ORDER BY id DESC LIMIT 1""",
            (first,)).fetchone()
        info = {**dict(row), "previous": previous[0] if previous else "", "alerts": status}
        info["elapsed"] = db.execute("SELECT SUM(elapsed) FROM polls WHERE id BETWEEN ? AND ?",
                                     (first, row["id"])).fetchone()[0]
        return info, pd.read_sql_query(
            "SELECT * FROM samples WHERE poll BETWEEN ? AND ?", db, params=(first, row["id"]))


def track_alerts(path: Path, end: pd.Timestamp, *, macro_only=False):
    """Check 14 days of news, plus all 30 days of scheduled US statistics.

    A single material first report is logged at P2 pending corroboration. Only
    a primary release or diverse support can promote it. A new article ID, not
    passage of time or expiry of an old report, is required to notify again.
    """
    from src.monitor import combine, situations, thread_reports

    end = pd.Timestamp(end).tz_convert("UTC")
    observations = recent(path, end, days=30, macro_only=macro_only)
    if not observations.empty:
        cutoff = (end - pd.Timedelta(days=14)).isoformat(timespec="seconds")
        keep = observations.published_at.gt(cutoff)
        if "macro_key" in observations:
            keep |= observations.macro_key.fillna("").ne("")
        observations = observations[keep]
    frame = combine(pd.DataFrame(), observations, end)
    if frame.empty:
        return []
    groups = thread_reports(frame)
    changes = []
    with closing(connect(path)) as db, db:
        prior = {}
        by_evidence = {}
        for old in db.execute("""SELECT thread, evidence, priority FROM alerts WHERE id IN
                (SELECT MAX(id) FROM alerts WHERE detected>=? AND detected<=?
                 AND (?=0 OR thread LIKE 'release:US %') GROUP BY thread)""",
                ((end - pd.Timedelta(days=30)).isoformat(timespec="microseconds"),
                 end.isoformat(timespec="microseconds"), int(macro_only))):
            prior[old["thread"]] = old
            for key in json.loads(old["evidence"]):
                by_evidence[key] = old["thread"]
        # Do not pull old stories into current corroboration counts. Reconcile
        # late publications separately, including after an interrupted alert pass.
        live = situations(groups, end, 24)
        # A current media rewrite must not mask a late official original.
        start = end - pd.Timedelta(hours=24)
        late = {k: [row for row in v if row["published_at"] <= start] for k, v in groups.items()}
        batches = [(live, False), (situations(late, end, 30*24), True)]
        for events, backfill in batches:
            for event in events.itertuples(index=False):
                identity = next((by_evidence[r["article_id"]] for r in groups[event.key]
                                 if r["article_id"] in by_evidence), event.key)
                old = prior.get(identity)
                if old is None and not event.major:
                    continue
                seen = set(json.loads(old["evidence"])) if old else set()
                fresh = set(event.ids) - seen
                if not fresh:
                    continue
                updates = [r for r in groups[event.key] if r["article_id"] in fresh]
                # Surface the triggering document, not an unrelated later explainer.
                trigger = max(updates, key=lambda r: (r["phase"] in {"否认/更正", "复牌安排"},
                              bool(r["major"]), "official" in r["channels"], r["collected_at"], r["published_at"]))
                if old is None:
                    change = "首次预警" if event.priority == "P1" else "首报待核"
                elif trigger["phase"] in {"否认/更正", "复牌安排"}:
                    change = trigger["phase"] if trigger["phase"] == "复牌安排" else "更正待核"
                elif event.priority == "P1" and old["priority"] != "P1":
                    change = "预警升级"
                else:
                    change = "后续报道"
                reasons = list(event.reasons)
                if trigger["macro_key"]:
                    numerical = trigger["phase"] == "官方序列"
                    if trigger.get("macro_dispute"):
                        change = "序列更新待核"
                    elif trigger["phase"] == "快讯待核":
                        reasons.insert(0, "媒体线索 · 不作原件")
                    else:
                        if old and change != "预警升级":
                            change = "序列更新待核" if numerical else "原件补齐"
                        reasons.insert(0, "官方统计序列 · 非新闻稿" if numerical else "BLS 新闻稿")
                if backfill or trigger["published_at"] <= end - pd.Timedelta(hours=24):
                    reasons.insert(0, change)
                    change = "迟到补报"
                elif event.priority == "P2" and old is None:
                    reasons.insert(0, "重大首报，待独立核实")
                alert = db.execute("""INSERT INTO alerts(detected,thread,change,priority,title,link,reasons,evidence,support)
                            VALUES(?,?,?,?,?,?,?,?,?)""",
                            (end.isoformat(timespec="microseconds"), identity, change, event.priority, trigger["title"],
                             trigger["url"], " · ".join(reasons), json.dumps(sorted(seen | fresh)), event.support))
                precise = not trigger["time_parse_error"] and trigger["published_at"] <= trigger["collected_at"]
                db.execute("INSERT INTO alert_times VALUES(?,?,?,?,?)", (
                    alert.lastrowid, trigger["published_at"].isoformat(), trigger["collected_at"].isoformat(),
                    datetime.now(UTC).isoformat(timespec="microseconds"), int(precise)))
                prior[identity] = {"evidence": json.dumps(sorted(seen | fresh)), "priority": event.priority}
                by_evidence.update({i: identity for i in fresh})
                changes.append((change, event.priority, trigger["title"]))
    return changes


def alert_history(path: Path, end: pd.Timestamp, hours: int):
    if not path.is_file():
        return []
    end = pd.Timestamp(end).tz_convert("UTC")
    with closing(connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='alerts'").fetchone():
            return []
        sql = "SELECT * FROM alerts"
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='alert_times'").fetchone():
            sql = "SELECT a.*, t.published,t.observed,t.logged,t.precise FROM alerts a LEFT JOIN alert_times t ON a.id=t.alert"
        return [dict(row) for row in db.execute(
            sql + " WHERE detected>? AND detected<=? ORDER BY id DESC",
            ((end-pd.Timedelta(hours=hours)).isoformat(timespec="microseconds"), end.isoformat(timespec="microseconds")))]
