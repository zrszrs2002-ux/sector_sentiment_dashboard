"""Validated RSS source configuration and publisher helpers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable

import pandas as pd

from src.config import RSS_SOURCES_PATH
from src.priority_feeds import DISCLOSURES


@dataclass(frozen=True)
class RssSource:
    name: str
    url: str
    kind: str
    source_weight: float
    enabled: bool
    max_entries: int
    fulltext_allowed: bool = True
    channel: str = "media"
    language: str = "en"
    publisher: str = ""
    monitor_only: bool = False
    adapter: str = "rss"
    interval_seconds: int = 900
    stale_hours: int = 72


def split_multi_value(value: object) -> set[str]:
    if not isinstance(value, str) and pd.isna(value):
        return set()
    return {
        item.strip()
        for item in re.split(r"[;|]+", str(value or ""))
        if item.strip()
    }


@lru_cache(maxsize=1)
def load_rss_sources() -> list[RssSource]:
    try:
        payload = json.loads(RSS_SOURCES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Failed to read RSS source config: {exc}") from exc

    sources: list[RssSource] = []
    for index, item in enumerate(payload.get("sources", []), start=1):
        try:
            source = RssSource(
                name=str(item["name"]).strip(),
                url=str(item["url"]).strip(),
                kind=str(item["kind"]).strip(),
                source_weight=float(item.get("source_weight", 1.0)),
                enabled=bool(item.get("enabled", True)),
                max_entries=max(1, int(item.get("max_entries", 20))),
                fulltext_allowed=bool(item.get("fulltext_allowed", True)),
                channel=item.get("channel", "media"),
                language=item.get("language", "en"),
                publisher=str(item.get("publisher", "")).strip(),
                monitor_only=bool(item.get("monitor_only", False)),
                adapter=item.get("adapter", "rss"),
                interval_seconds=int(item.get("interval_seconds", 900)),
                stale_hours=int(item.get("stale_hours", 72)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"RSS source config item {index} is invalid: {exc}") from exc
        if not source.name or not source.url or source.kind not in {"ticker_template", "market"}:
            raise RuntimeError(f"RSS source config item {index} is missing a name/URL, or has an invalid kind.")
        if not 0 < source.source_weight <= 1:
            raise RuntimeError(f"RSS source {source.name}'s source_weight must be in (0, 1].")
        if source.channel not in {"media", "official", "community", "aggregator"}:
            raise RuntimeError(f"Invalid channel for {source.name}")
        if source.adapter not in {"rss", "pbc", "stats", "csrc", "stcn", "halt", "hkma", "bls_api", "fred", *DISCLOSURES}:
            raise RuntimeError(f"Unknown feed adapter for {source.name}")
        if source.interval_seconds < 60 or source.stale_hours <= 0:
            raise RuntimeError(f"Invalid cadence for {source.name}")
        if source.adapter != "rss" and (not source.monitor_only or source.fulltext_allowed):
            raise RuntimeError(f"Structured notices must stay monitor-only: {source.name}")
        if source.language not in {"en", "zh"} or (
            (source.language != "en" or source.channel == "community") and not source.monitor_only
        ):
            raise RuntimeError(f"Non-English and discussion feeds must be monitor_only: {source.name}")
        if any(source.name == other.name for other in sources):
            raise RuntimeError(f"Duplicate feed name: {source.name}")
        sources.append(source)
    return sources


def enabled_rss_sources() -> list[RssSource]:
    return [source for source in load_rss_sources() if source.enabled]


def source_weight_for_names(value: object) -> float:
    configured = {source.name: source.source_weight for source in load_rss_sources()}
    weights = [configured.get(name, 1.0) for name in split_multi_value(value)]
    return max(weights, default=1.0)


def fulltext_allowed_for_names(value: object) -> bool:
    configured = {source.name: source.fulltext_allowed for source in load_rss_sources()}
    names = split_multi_value(value)
    return any(configured.get(name, False) for name in names)


def distinct_value_count(
    values: Iterable[object], fallback_values: Iterable[object] | None = None
) -> int:
    distinct: set[str] = set()
    primary = list(values)
    fallback = list(fallback_values) if fallback_values is not None else [""] * len(primary)
    for index, value in enumerate(primary):
        resolved = split_multi_value(value)
        if not resolved and index < len(fallback):
            resolved = split_multi_value(fallback[index])
        distinct.update(resolved)
    return len(distinct)
