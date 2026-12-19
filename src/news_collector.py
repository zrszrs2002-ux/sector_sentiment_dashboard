"""Shared public RSS capture; only full runs hand eligible reports to the financial pipeline."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import perf_counter, sleep, struct_time, time
from typing import Any
from urllib.parse import urlsplit

import pandas as pd
from filelock import FileLock, Timeout

try:
    import feedparser
    import requests
except ImportError:  # pragma: no cover - provide a clear message when a runtime dependency is missing
    feedparser = None
    requests = None

from src.article_pipeline import (
    data_source_for_output_path,
    process_articles_incremental,
    write_pipeline_outputs,
)
from src.brief_generator import maybe_generate_daily_brief
from src.config import (
    EXPECTED_ARTICLE_COLUMNS,
    MONITOR_DB,
    RAW_ARTICLES_PATH,
    RAW_SQLITE_WARNING_MB,
    REAL_PROCESSED_ARTICLES_PATH,
    RSS_REQUEST_TIMEOUT_SECONDS,
    RSS_WORKERS,
    RSS_PER_HOST,
    RSS_USER_AGENT,
)
from src.mapping import load_company_mapping
from src.finance_scope import relevant
from src.priority_feeds import DISCLOSURES, LISTS, disclosure_entries, halt_entries, release_list
from src import monitor_store as inbox
from src import macro_data
from src.monitor_store import FeedResult
from src.preprocessing import read_article_csv, repair_mojibake, write_article_csv
from src.rss_sources import (
    RssSource,
    enabled_rss_sources,
    source_weight_for_names,
    split_multi_value,
)


@dataclass(frozen=True)
class FeedConfig:
    source: str
    url: str
    source_weight: float
    max_entries: int
    fulltext_allowed: bool
    ticker: str = ""
    company: str = ""
    sector: str = ""
    channel: str = "media"
    language: str = "en"
    monitor_only: bool = False
    etag: str = ""
    modified: str = ""
    adapter: str = "rss"
    interval_seconds: int = 900
    stale_hours: int = 72
    publisher: str = ""


def require_dependencies() -> None:
    if feedparser is None or requests is None:
        raise RuntimeError(
            "Missing RSS fetch dependencies. Run `python setup_env.py` first "
            "to make sure feedparser and requests are installed."
        )


def strip_html(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = html.unescape(text)
    text = repair_mojibake(text)
    return re.sub(r"\s+", " ", text).strip()


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


RSS_PUBLISHED_AT_ERROR = "published_at: missing/unparseable in RSS; fallback=collected_at"


def parsed_time_to_utc(value: Any, collected_at: str) -> tuple[str, str]:
    """Convert RSS publication time to UTC ISO 8601; fall back to collection time and return an error on failure."""
    if isinstance(value, (struct_time, tuple)) and len(value) >= 6:
        try:
            parsed = datetime(*value[:6], tzinfo=UTC)
            return parsed.isoformat(timespec="seconds"), ""
        except (TypeError, ValueError, OverflowError):
            return collected_at, RSS_PUBLISHED_AT_ERROR

    if value:
        try:
            try:
                parsed = parsedate_to_datetime(str(value))
            except (TypeError, ValueError):
                parsed = datetime.fromisoformat(str(value))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC).isoformat(timespec="seconds"), ""
        except (TypeError, ValueError, OverflowError):
            pass

    return collected_at, RSS_PUBLISHED_AT_ERROR


def article_id_for(url: str, title: str) -> str:
    digest = hashlib.sha1(f"{url}|{title}".encode("utf-8")).hexdigest()[:16]
    return f"rss-{digest}"


def build_feed_configs() -> list[FeedConfig]:
    mapping = load_company_mapping()
    configs: list[FeedConfig] = []
    for source in enabled_rss_sources():
        if source.kind == "market":
            configs.append(feed_config_from_source(source))
            continue

        seen_tickers: set[str] = set()
        for item in mapping["companies"]:
            ticker = item["ticker"].strip().upper()
            if not ticker or ticker in seen_tickers:
                continue
            seen_tickers.add(ticker)
            configs.append(
                feed_config_from_source(
                    source,
                    ticker=ticker,
                    company=item["company"],
                    sector=item["sector"],
                )
            )
    return configs


def feed_config_from_source(
    source: RssSource,
    ticker: str = "",
    company: str = "",
    sector: str = "",
) -> FeedConfig:
    return FeedConfig(
        source=source.name,
        url=source.url.format(ticker=ticker) if ticker else source.url,
        source_weight=source.source_weight,
        max_entries=source.max_entries,
        fulltext_allowed=source.fulltext_allowed,
        ticker=ticker,
        company=company,
        sector=sector,
        channel=source.channel,
        language=source.language,
        monitor_only=source.monitor_only,
        adapter=source.adapter,
        interval_seconds=source.interval_seconds,
        stale_hours=source.stale_hours,
        publisher=source.publisher,
    )


def entry_publisher(entry: Any, fallback: str) -> str:
    for key in ("source", "publisher", "dc_publisher"):
        value = entry.get(key)
        if hasattr(value, "get"):
            value = value.get("title") or value.get("name") or value.get("value")
        cleaned = strip_html(value)
        if cleaned:
            return cleaned
    return fallback


def entry_to_record(entry: Any, feed_config: FeedConfig, collected_at: str) -> dict[str, str]:
    title = strip_html(entry.get("title", ""))
    summary_html = entry.get("summary", "") or entry.get("description", "")
    # A Google News digest is a list of OTHER headlines, not this item's
    # synopsis. Feeding it to the scorer or linker can join unrelated issuers.
    summary = ("" if feed_config.source.startswith("Google News") and
               len(re.findall(r"<li\b", summary_html, re.I)) > 1 else strip_html(summary_html))
    url = str(entry.get("link", "")).strip()
    if feed_config.source == "BOJ Releases" and url.startswith("http://www.boj.or.jp/"):
        url = "https://" + url.removeprefix("http://")
    published_value = entry.get("published_parsed") or entry.get("updated_parsed") or entry.get("published") or entry.get("updated")
    published_at, time_parse_error = parsed_time_to_utc(published_value, collected_at)
    time_parse_error = time_parse_error or entry.get("precision", "")
    if not time_parse_error and feed_config.adapter == "hkma" and "00:00:00" in str(entry.get("published")):
        time_parse_error = "precision: date only"

    record = {
        "article_id": article_id_for(url, title),
        "source": feed_config.source,
        "publisher": entry_publisher(entry, feed_config.source),
        "title": title,
        "summary": summary,
        "content": summary,
        "body_text": "",
        "content_level": "summary",
        "rescored": "False",
        "url": url,
        "published_at": published_at,
        "collected_at": collected_at,
        "time_parse_error": time_parse_error,
        "language": feed_config.language,
        "tickers": entry.get("symbol", "") if feed_config.adapter in {"halt", *DISCLOSURES} else feed_config.ticker,
        "companies": feed_config.company,
        "sector": feed_config.sector,
        "topic": "",
        "sentiment_score": "0",
        "p_positive": "0",
        "p_neutral": "0",
        "p_negative": "0",
        "optimism": "0",
        "fear": "0",
        "uncertainty": "0",
        "attention": "0",
        "attention_weight": "0",
        "disagreement": "0",
        "disagreement_input": "0",
        "risk_intensity": "0",
        "risk_category": "",
        "evidence_sentence": "",
        "model_confidence": "0",
        "relevance_weight": "0",
        "time_weight": "0",
        "source_weight": f"{feed_config.source_weight:.3f}",
        "agg_weight": "0",
        "is_duplicate": "False",
        "dedup_factor": "1.0",
    }
    output = {column: record.get(column, "") for column in EXPECTED_ARTICLE_COLUMNS}
    if feed_config.source in macro_data.INDICATORS and not time_parse_error:
        from src.release_watch import schedule
        for slot in schedule():
            if macro_data.primary_match(output, slot, datetime.fromisoformat(collected_at)):
                output["macro_key"] = macro_data.slot_key(slot)
                break
    elif feed_config.source in macro_data.RAPID_MEDIA and not time_parse_error:
        from src.release_watch import schedule
        output["macro_key"] = macro_data.wire_slot(output, schedule())
    return output


def _retry_at(response) -> int:
    value = response.headers.get("Retry-After", "")
    now = int(time())
    if value.isdecimal():
        return now + int(value)
    if value:
        try:
            return int(parsedate_to_datetime(value).timestamp())
        except (TypeError, ValueError, OverflowError):
            pass
    return now + 900


def _disclosure_feed(config, headers, result):
    """Read the official filing index only, never the linked PDF."""
    headers["Accept"] = "application/json"
    def read(params):
        if params["pageNum"] != "1":
            sleep(0.4)
        with requests.post(config.url, headers=headers, data=params, timeout=8, stream=True,
                           allow_redirects=False) as response:
            result.status = response.status_code
            if result.status in {429, 503}:
                result.retry_at = _retry_at(response)
            elif result.status == 403:
                result.retry_at = int(time()) + 6*3600
            if result.status != 200:
                raise ValueError("disclosure page unavailable")
            content = bytearray()
            for chunk in response.iter_content(65536):
                content.extend(chunk)
                if len(content) > 2*1024*1024:
                    raise ValueError("disclosure page too large")
            return json.loads(content)
    try:
        rows, result.invalid, result.truncated, result.error = disclosure_entries(
            config.adapter, datetime.now(UTC), config.max_entries, read)
    except Exception as exc:
        result.error = f"HTTP {result.status}" if result.status not in {0,200} else type(exc).__name__
        return result
    collected = utc_now_iso()
    result.records = [entry_to_record(r,config,collected) for r in rows]
    result.received = len(rows) + result.invalid
    result.empty_market = not result.received and not result.truncated and not result.error
    result.newest = max((r["published_at"] for r in result.records), default="")
    result.oldest = min((r["published_at"] for r in result.records), default="")
    return result


def _macro_feed(config):
    """Public statistics only. Never fall back from a missing month to the previous one."""
    from src.release_watch import schedule
    slots = schedule()
    api = config.adapter == "bls_api"
    headers = {"User-Agent": RSS_USER_AGENT, "Accept": "application/json" if api else "text/csv"}
    options = dict(headers=headers, timeout=(4, 8), stream=True, allow_redirects=False)
    if api:
        response = requests.post(config.url, json=macro_data.api_request(datetime.now(UTC)), **options)
    else:
        response = requests.get(config.url, **options)
    with response:
        status = response.status_code
        if status != 200:
            retry = _retry_at(response) if status in {429, 503} else 0
            if status == 403:
                retry = int(time()) + 6*3600
            return FeedResult(error=f"HTTP {status}", status=status, retry_at=retry)
        body = bytearray()
        for chunk in response.iter_content(65536):
            body.extend(chunk)
            if len(body) > 2*1024*1024:
                return FeedResult(error="oversized statistics", status=status)
    points = macro_data.parse_bls(body) if api else macro_data.parse_fred(body)
    now = datetime.now(UTC)
    records = macro_data.observations(config.source, points, slots, now)
    expected = [slot for slot in slots if slot["sources"][0] in macro_data.INDICATORS
                and 0 <= (now - slot["time"]).total_seconds() < 30*86400]
    missing = [s["label"] for s in expected if macro_data.slot_key(s) not in {r["macro_key"] for r in records}]
    return FeedResult(records=records, status=status, received=len(records), empty_market=not expected,
                      error="等待本期：" + "、".join(missing) if missing else "",
                      newest=max((r["published_at"] for r in records), default=""))


def fetch_feed(feed_config: FeedConfig) -> FeedResult:
    """Read public feed metadata only. An invalid entry must not discard its siblings."""
    require_dependencies()
    headers = {"User-Agent": RSS_USER_AGENT, "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8"}
    if feed_config.etag:
        headers["If-None-Match"] = feed_config.etag
    if feed_config.modified:
        headers["If-Modified-Since"] = feed_config.modified
    result = FeedResult()
    if feed_config.adapter in DISCLOSURES:
        return _disclosure_feed(feed_config, headers, result)
    try:
        if feed_config.adapter in {"bls_api", "fred"}:
            return _macro_feed(feed_config)
        if feed_config.adapter in LISTS:
            headers["Accept"] = "text/html"
        timeout = 6 if feed_config.interval_seconds < 900 else RSS_REQUEST_TIMEOUT_SECONDS
        with requests.get(feed_config.url, headers=headers, stream=True, timeout=timeout) as response:
            result.status = response.status_code
            if result.status == 304 and (feed_config.etag or feed_config.modified):
                return result
            if result.status != 200:
                if result.status in {429, 503}:
                    result.retry_at = _retry_at(response)
                elif result.status == 403:
                    result.retry_at = int(time()) + 6 * 3600
                return FeedResult(status=0 if result.status == 304 else result.status,
                                  error=f"HTTP {result.status}", retry_at=result.retry_at)
            body = bytearray()
            for chunk in response.iter_content(65536):
                body.extend(chunk)
                if len(body) > 6 * 1024 * 1024:
                    return FeedResult(error="oversized feed")
            result.etag = response.headers.get("ETag", "")
            result.modified = response.headers.get("Last-Modified", "")
        collected_at = utc_now_iso()
        if feed_config.adapter in LISTS:
            entries, result.invalid = release_list(bytes(body), feed_config.url, feed_config.adapter,
                                                   datetime.fromisoformat(collected_at))
        else:
            parsed = feedparser.parse(bytes(body))
            entries = parsed.entries
            if feed_config.adapter == "halt":
                if not entries and parsed.version.startswith("rss") and not parsed.bozo:
                    result.empty_market = True
                entries, result.invalid = halt_entries(entries)
        result.received = len(entries) + result.invalid
        for pos, entry in enumerate(entries):
            if len(result.records) >= feed_config.max_entries:
                result.truncated = len(entries) - pos
                break
            try:
                record = entry_to_record(entry, feed_config, collected_at)
                url = urlsplit(record["url"])
                if (not record["title"] or url.scheme not in {"http", "https"} or not url.hostname
                        or url.username is not None or len(record["summary"]) > 120000):
                    result.invalid += 1
                    continue
                if not record["time_parse_error"] or record["time_parse_error"].startswith("precision:"):
                    stamp = record["published_at"]
                    result.newest = max(result.newest, stamp)
                    result.oldest = min(result.oldest or stamp, stamp)
                if record.get("macro_key") or relevant(record):
                    result.records.append(record)
                else:
                    result.filtered += 1
            except (TypeError, ValueError, OverflowError, AttributeError):
                result.invalid += 1
        if not result.records and not result.filtered and not result.empty_market:
            result.error = "no usable entries"
        return result
    except Exception as exc:  # A transport/parser failure belongs to this feed, not to the batch.
        return FeedResult(error=type(exc).__name__)


def monitor_path():
    return RAW_ARTICLES_PATH.parent / MONITOR_DB.parent.name / MONITOR_DB.name


def _fetch_wave(configs, states, fast, workers=None):
    hosts = defaultdict(list)
    for pos, config in enumerate(configs):
        hosts[urlsplit(config.url).hostname].append(pos)
    results = [None] * len(configs)

    def lane(positions):
        for pos in positions:
            config = configs[pos]
            previous = states.get(inbox.feed_key(config), {})
            if previous.get("retry_at", 0) > time():
                results[pos] = FeedResult(error="cooldown", retry_at=previous["retry_at"])
                continue
            if fast:
                config = replace(config, etag=previous.get("etag", ""), modified=previous.get("modified", ""))
            before = perf_counter()
            for _ in range(2):
                try:
                    response = fetch_feed(config)
                except Exception as exc:
                    response = FeedResult(error=type(exc).__name__)
                if not isinstance(response, FeedResult):
                    records, error = response
                    response = FeedResult(records, error or "", received=len(records))
                # Reconnect once; never weaken TLS, retry a refused request or ignore 429.
                if config.adapter in {"halt", "bls_api", "fred"} or response.error not in {"SSLError", "ConnectionError", "ConnectTimeout"}:
                    break
            # Also enforce the boundary for adapters returning a batch directly.
            eligible = [r for r in response.records if r.get("macro_key") or relevant(r)]
            response.filtered += len(response.records) - len(eligible)
            response.records = eligible
            response.elapsed_ms = round(1000 * (perf_counter() - before))
            results[pos] = response

    lanes = []
    for host, indices in hosts.items():
        width = 1 if host == "www.cninfo.com.cn" else RSS_PER_HOST
        lanes.extend(indices[offset::width] for offset in range(min(len(indices), width)))
    with ThreadPoolExecutor(max_workers=workers or RSS_WORKERS) as pool:
        list(pool.map(lane, sorted(lanes, key=len, reverse=True)))
    return results


def poll_feeds(configs: list[FeedConfig], *, fast: bool, scheduled=False, priority_only=False, macro_only=False):
    """Commit priority evidence before starting slow ticker scans. One cursor per feed."""
    path = monitor_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # A manual macro check should queue behind an in-flight cycle, not
    # immediately fail just because the desktop watcher is already running.
    timeout = 90 if not fast else 30 if macro_only and not scheduled else 0
    with FileLock(str(path) + ".lock", timeout=timeout):
        states = inbox.initialize(path)
        inbox.import_finance_history(path, configs)
        from src.release_watch import RAPID_MEDIA, hot_sources
        hot = hot_sources(datetime.now(UTC))
        def priority(c):
            return c.interval_seconds <= 180 or c.source in hot
        requested = [c for c in configs if priority(c)] if priority_only else configs
        if macro_only:
            requested = [c for c in configs if c.source in macro_data.PROVIDERS]
        due = inbox.select_due(path, requested, states, time(), scheduled)
        responses = {}
        added, changes = 0, []
        first_poll = None
        flash = [c for c in due if c.source in hot and
                 (c.source in RAPID_MEDIA or c.source in macro_data.INDICATORS)]
        ordinary = [c for c in due if c.source not in macro_data.PROVIDERS and c not in flash]
        series = [c for c in due if c.source in macro_data.PROVIDERS]
        waves = [("flash", flash), ("priority", [c for c in ordinary if priority(c)]),
                 ("fast" if fast else "full", [c for c in ordinary if not priority(c)])]

        def publish(mode, wave, results, elapsed):
            nonlocal first_poll, added, changes
            responses.update((inbox.feed_key(c), r) for c, r in zip(wave, results, strict=True))
            added += inbox.record_poll(path, wave, results, states, mode, elapsed, first_poll=first_poll)
            poll = inbox.latest_poll(path)
            first_poll = first_poll or poll["id"]
            if any(result.ok for result in results):
                try:
                    cutoff = pd.Timestamp(poll["finished"])
                    # Fast path: never make a macro print wait for a full news graph rebuild.
                    if mode in {"macro", "flash"}:
                        alerts = inbox.track_alerts(path, cutoff, macro_only=True)
                        if mode == "flash" and any(not r.get("macro_key") for item in results for r in item.records):
                            alerts.extend(inbox.track_alerts(path, cutoff))
                    else:
                        alerts = inbox.track_alerts(path, cutoff)
                except Exception as exc:
                    print(f"Alert log incomplete: {type(exc).__name__}", file=sys.stderr)
                    alerts = None
                inbox.log_alert_check(path, poll["id"], alerts)
                if alerts is None:
                    changes = None
                elif changes is not None:
                    changes.extend(alerts)

        def capture(mode, wave):
            if not wave:
                return
            started = perf_counter()
            results = _fetch_wave(wave, states, fast)
            publish(mode, wave, results, perf_counter()-started)

        # Only the announcement sprint has one dispatch per route. These
        # sources have distinct hosts; respect the global and per-host limits.
        if series or flash:
            started = perf_counter()
            urgent = [("flash", [c]) for c in flash] + [("macro", [c]) for c in series]
            ordinary_priority = waves[1][1]
            with ThreadPoolExecutor(max_workers=RSS_WORKERS) as pool:
                tasks = {pool.submit(_fetch_wave, batch, states, fast, 1): (mode, batch)
                         for mode, batch in urgent}
                if not flash and ordinary_priority:
                    workers = max(1, RSS_WORKERS - len(series))
                    tasks[pool.submit(_fetch_wave, ordinary_priority, states, fast, workers)] = waves[1]
                for task in as_completed(tasks):
                    mode, batch = tasks[task]
                    current = perf_counter()
                    publish(mode, batch, task.result(), current-started)
                    # Do not attribute the previous batch's alert computation to network I/O.
                    started = perf_counter()
            if flash:
                capture(*waves[1])
        else:
            capture(*waves[1])
        capture(*waves[2])
        ordered = due if fast else configs
        return [responses.get(inbox.feed_key(c), FeedResult(error="minimum interval")) for c in ordered], added, changes


def fast_scan(*, scheduled=False, priority_only=False, macro_only=False) -> dict:
    """Capture headlines immediately. No models, article scraping, briefs or CSV writes."""
    started = perf_counter()
    configs = build_feed_configs()
    results, added, alerts = poll_feeds(configs, fast=True, scheduled=scheduled, priority_only=priority_only,
                                       macro_only=macro_only)
    return {"feeds": len(results), "ok": sum(r.ok for r in results),
            "unchanged": sum(r.status == 304 for r in results),
            "filtered": sum(r.filtered for r in results),
            "received": sum(r.received for r in results), "kept": sum(len(r.records) for r in results),
            "new_observations": added, "alerts": alerts, "elapsed": round(perf_counter() - started, 2)}


def raw_record_key(record: dict[str, str]) -> tuple[str, str]:
    return (str(record.get("url", "")).strip().lower(), str(record.get("title", "")).strip().lower())


def split_context_values(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(";") if item.strip()]


def merge_context_values(left: str, right: str) -> str:
    values: list[str] = []
    seen: set[str] = set()
    for item in split_context_values(left) + split_context_values(right):
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        values.append(item)
    return ";".join(values)


def merge_sector_context(left: str, right: str) -> str:
    left_value = str(left or "").strip()
    right_value = str(right or "").strip()
    if not left_value:
        return right_value
    if not right_value or left_value == right_value:
        return left_value
    # Clear a single-sector fallback when multiple ticker feeds span different sectors,
    # preventing the first fetched feed from dominating assignment.
    return ""


def merge_raw_context(target: dict[str, str], incoming: dict[str, str]) -> bool:
    before = (
        target.get("tickers", ""),
        target.get("companies", ""),
        target.get("source", ""),
        target.get("publisher", ""),
        target.get("source_weight", ""),
        target.get("sector", ""),
    )
    target["tickers"] = merge_context_values(target.get("tickers", ""), incoming.get("tickers", ""))
    target["companies"] = merge_context_values(target.get("companies", ""), incoming.get("companies", ""))
    target["source"] = merge_context_values(target.get("source", ""), incoming.get("source", ""))
    target["publisher"] = merge_context_values(
        target.get("publisher", ""), incoming.get("publisher", "")
    )
    try:
        target_weight = float(target.get("source_weight", 0) or 0)
    except (TypeError, ValueError):
        target_weight = 0.0
    try:
        incoming_weight = float(incoming.get("source_weight", 0) or 0)
    except (TypeError, ValueError):
        incoming_weight = 0.0
    target["source_weight"] = f"{max(target_weight, incoming_weight, 1e-9):.3f}"
    target["sector"] = merge_sector_context(target.get("sector", ""), incoming.get("sector", ""))
    target["time_parse_error"] = merge_context_values(target.get("time_parse_error", ""), incoming.get("time_parse_error", ""))
    target["processing_error"] = merge_context_values(target.get("processing_error", ""), incoming.get("processing_error", ""))
    after = (
        target.get("tickers", ""),
        target.get("companies", ""),
        target.get("source", ""),
        target.get("publisher", ""),
        target.get("source_weight", ""),
        target.get("sector", ""),
    )
    return before != after


def read_existing_raw_records() -> list[dict[str, str]]:
    if not RAW_ARTICLES_PATH.exists() or RAW_ARTICLES_PATH.stat().st_size == 0:
        return []
    records = read_article_csv(RAW_ARTICLES_PATH)
    for record in records:
        record["publisher"] = record.get("publisher", "") or record.get("source", "")
        if not str(record.get("source_weight", "")).strip():
            record["source_weight"] = f"{source_weight_for_names(record.get('source', '')):.3f}"
        record["content_level"] = record.get("content_level", "") or (
            "fulltext" if record.get("body_text") else "summary"
        )
        record["rescored"] = record.get("rescored", "") or "False"
    return records


def merge_raw_records(existing: list[dict[str, str]], fetched: list[dict[str, str]]) -> tuple[list[dict[str, str]], int, int, list[dict[str, str]]]:
    """Append RSS records; merge ticker/company context for duplicate URL-title pairs without losing later feed data."""
    merged_records = [dict(record) for record in existing]
    existing_by_key = {
        raw_record_key(record): record
        for record in merged_records
        if raw_record_key(record) != ("", "")
    }
    new_records: list[dict[str, str]] = []
    merged_context_count = 0

    for record in fetched:
        key = raw_record_key(record)
        if not key[0] and not key[1]:
            continue
        if key in existing_by_key:
            if merge_raw_context(existing_by_key[key], record):
                merged_context_count += 1
            continue
        existing_by_key[key] = record
        new_records.append(record)

    return merged_records + new_records, len(new_records), merged_context_count, new_records


def collect_rss_news(process: bool = True, *, generate_brief: bool = True) -> dict[str, Any]:
    """Serialize read/merge/publish across scheduled runs and dashboard sessions."""
    RAW_ARTICLES_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(RAW_ARTICLES_PATH) + ".lock", timeout=0):
            return _collect_rss_news(process, generate_brief=generate_brief)
    except Timeout as exc:
        raise RuntimeError("Another news refresh is already running.") from exc


def _collect_rss_news(process: bool, *, generate_brief: bool) -> dict[str, Any]:
    collection_started = perf_counter()
    require_dependencies()
    feed_configs = build_feed_configs()
    fetched_count = 0
    financial_feeds = 0
    failures: list[dict[str, str]] = []
    successful_feed_count = 0
    source_stats: dict[str, dict[str, Any]] = {}

    responses, added, alerts = poll_feeds(feed_configs, fast=False)
    for feed_config, response in zip(feed_configs, responses, strict=True):
        records, error = response
        stats = source_stats.setdefault(
            feed_config.source,
            {"source": feed_config.source, "feed_attempts": 0, "successful_feeds": 0, "fetched_count": 0},
        )
        stats["feed_attempts"] += 1
        if not response.ok and not error:
            error = "No usable articles."
        if error:
            failures.append({"source": feed_config.source, "url": feed_config.url, "error": error})
        if response.ok:
            successful_feed_count += 1
            stats["successful_feeds"] += 1
        if records:
            stats["fetched_count"] += len(records)
            fetched_count += len(records)
            financial_feeds += int(not feed_config.monitor_only)

    feed_elapsed_seconds = perf_counter() - collection_started

    # A healthy feed with no relevant articles is not an English model input.
    all_failed = financial_feeds == 0
    watermark, fetched_records = inbox.pending_records(monitor_path()) if not all_failed else (0, [])
    existing_records = read_existing_raw_records() if not all_failed else []
    merged_records, new_record_count, merged_context_count, new_records = merge_raw_records(existing_records, fetched_records)
    if new_record_count or merged_context_count:
        write_article_csv(RAW_ARTICLES_PATH, merged_records)
    inbox.delivered(monitor_path(), watermark)

    processed_count = 0
    incremental_new_count = 0
    reused_count = 0
    brief_result: dict[str, str] = {"status": "skipped", "message": "Processing pipeline did not run; brief gate skipped."}
    fulltext_result: dict[str, Any] = {
        "selected_count": 0,
        "attempted_count": 0,
        "success_count": 0,
        "failed_count": 0,
        "rescored_count": 0,
        "elapsed_seconds": 0.0,
        "comparisons": [],
    }
    processed_records_for_stats: list[dict[str, str]] = []
    if process and not all_failed and merged_records:
        process_result = process_articles_incremental(
            RAW_ARTICLES_PATH, REAL_PROCESSED_ARTICLES_PATH, new_records, persist=False, raw_records=merged_records
        )
        from src.fulltext_fetcher import fetch_and_rescore_fulltext, sync_fulltext_to_raw

        # A legacy article remains in the archive, but a new scan must not
        # retrieve non-financial pages or let them consume the full-text quota.
        archive = process_result["records"]
        financial = [r for r in archive if relevant(r)]
        fulltext_result_with_records = fetch_and_rescore_fulltext(financial)
        rescored = {r["article_id"]: r for r in fulltext_result_with_records.pop("records")}
        final_records = [rescored.get(r["article_id"], r) for r in archive]
        fulltext_result = fulltext_result_with_records
        if fulltext_result["rescored_count"]:
            sync_fulltext_to_raw(merged_records, list(rescored.values()))
            write_article_csv(RAW_ARTICLES_PATH, merged_records)
        # Publish only the final version, never an intermediate summary-only snapshot.
        write_pipeline_outputs(
            REAL_PROCESSED_ARTICLES_PATH, final_records,
            data_source_for_output_path(REAL_PROCESSED_ARTICLES_PATH),
        )
        processed_count = len(final_records)
        processed_records_for_stats = list(rescored.values())
        incremental_new_count = int(process_result["new_count"])
        reused_count = int(process_result["reused_count"])
        if generate_brief:
            brief_result = maybe_generate_daily_brief()
        else:
            brief_result = {"status": "skipped", "message": "Local scan only; no API call."}

    raw_size_warning = ""
    if RAW_ARTICLES_PATH.exists():
        raw_size_mb = RAW_ARTICLES_PATH.stat().st_size / (1024 * 1024)
        if raw_size_mb > RAW_SQLITE_WARNING_MB:
            raw_size_warning = (
                f"raw_articles.csv is currently about {raw_size_mb:.1f}MB; migrating to SQLite is recommended down the line. "
                "This version does not migrate automatically yet."
            )
            print(raw_size_warning)

    publisher_counts: Counter[str] = Counter()
    for record in processed_records_for_stats:
        publisher_counts.update(
            split_multi_value(record.get("publisher", "") or record.get("source", ""))
        )
    return {
        "feed_count": len(feed_configs),
        "successful_feed_count": successful_feed_count,
        "failed_feed_count": len(failures),
        "fetched_count": fetched_count,
        "filtered_count": sum(response.filtered for response in responses),
        "new_observations": added,
        "alerts": alerts,
        "queued_count": len(fetched_records),
        "new_record_count": new_record_count,
        "merged_context_count": merged_context_count,
        "raw_total_count": len(merged_records),
        "processed_count": processed_count,
        "incremental_new_count": incremental_new_count,
        "reused_count": reused_count,
        "brief_result": brief_result,
        "raw_size_warning": raw_size_warning,
        "all_failed": all_failed,
        "failures": failures,
        "source_results": list(source_stats.values()),
        "fulltext_result": fulltext_result,
        "publisher_top15": publisher_counts.most_common(15),
        "feed_elapsed_seconds": round(feed_elapsed_seconds, 3),
        "total_elapsed_seconds": round(perf_counter() - collection_started, 3),
        "message": "No scoring feed returned usable news. Previous data, snapshots and brief were preserved." if all_failed else "",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch RSS financial news and refresh real news data.")
    parser.add_argument("--no-process", action="store_true", help="Only update raw_articles.csv, without generating real_processed_articles.csv")
    args = parser.parse_args()

    try:
        result = collect_rss_news(process=not args.no_process)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    if result["all_failed"]:
        print(result["message"], file=sys.stderr)
        for failure in result["failures"][:10]:
            print(f"- {failure['source']}: {failure['error']}", file=sys.stderr)
        raise SystemExit(1)
    print(
        "RSS fetch complete: "
        f"{result['feed_count']} feeds total, "
        f"{result['successful_feed_count']} succeeded, "
        f"{result['failed_feed_count']} failed, "
        f"{result['fetched_count']} parsed this run, "
        f"{result['new_record_count']} new, "
        f"{result['merged_context_count']} merged duplicate contexts, "
        f"{result['raw_total_count']} raw total, "
        f"{result['processed_count']} processed."
    )
    print(f"Incremental processing: {result['incremental_new_count']} new this run, {result['reused_count']} reused.")
    if result.get("fulltext_result"):
        fulltext = result["fulltext_result"]
        print(
            "Full-text fetch: "
            f"attempted {fulltext.get('attempted_count', 0)}, succeeded {fulltext.get('success_count', 0)}, "
            f"failed {fulltext.get('failed_count', 0)}, rescored {fulltext.get('rescored_count', 0)}, "
            f"took {fulltext.get('elapsed_seconds', 0):.1f}s."
        )
        for comparison in fulltext.get("comparisons", [])[:3]:
            print(
                f"- {comparison.get('title', '')} | "
                f"summary {comparison.get('summary_sentiment_score', 0):.3f} -> "
                f"full text {comparison.get('fulltext_sentiment_score', 0):.3f} | "
                f"evidence: {comparison.get('fulltext_evidence_sentence', '')}"
            )
    if result.get("source_results"):
        print("Per-source counts:")
        for source_result in result["source_results"]:
            print(
                f"- {source_result['source']}: {source_result['fetched_count']} items "
                f"({source_result['successful_feeds']}/{source_result['feed_attempts']} feeds succeeded)"
            )
    if result.get("publisher_top15"):
        print("Publisher Top15:")
        for publisher, count in result["publisher_top15"]:
            print(f"- {publisher}: {count}")
    print(
        f"Elapsed: RSS {result.get('feed_elapsed_seconds', 0):.1f}s, "
        f"full text {result.get('fulltext_result', {}).get('elapsed_seconds', 0):.1f}s, "
        f"total {result.get('total_elapsed_seconds', 0):.1f}s."
    )
    if result.get("raw_size_warning"):
        print(result["raw_size_warning"])
    if result.get("brief_result"):
        print(f"Brief gate: {result['brief_result'].get('message', '')}")
    if result["failures"]:
        print("Failed source summary:")
        for failure in result["failures"][:10]:
            print(f"- {failure['source']} | {failure['url']} | {failure['error']}")


if __name__ == "__main__":
    main()
