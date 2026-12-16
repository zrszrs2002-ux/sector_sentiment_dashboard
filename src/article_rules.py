"""Shared, model-free rules for newly collected articles and archive replays."""

from __future__ import annotations

import re

from src.config import PIPELINE_REVISION
from src.mapping import map_article
from src.scoring import calculate_risk_intensity
from src.sentiment_model import ArticleSentiment
from src.topic_risk_tagger import TagResult, tag_article


def normalize_evidence_text(value: str) -> str:
    lowered = str(value or "").lower()
    lowered = re.sub(r"[^a-z0-9]+", " ", lowered)
    return re.sub(r"\s+", " ", lowered).strip()


def article_parts(record: dict[str, str], fields: list[str]) -> list[str]:
    parts: list[str] = []
    seen: set[str] = set()
    for field in fields:
        value = str(record.get(field, "") or "").strip()
        key = normalize_evidence_text(value)
        if not value or not key or key in seen:
            continue
        seen.add(key)
        parts.append(value)
    return parts


def join_sentence_parts(parts: list[str]) -> str:
    normalized_parts: list[str] = []
    for part in parts:
        if part[-1] in ".!?":
            normalized_parts.append(part)
        else:
            normalized_parts.append(f"{part}.")
    return " ".join(normalized_parts)


def split_semicolon_values(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(";") if item.strip()]


def merge_semicolon_values(*values: str) -> str:
    merged: list[str] = []
    seen: set[str] = set()
    for value in values:
        for item in split_semicolon_values(value):
            key = item.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return ";".join(merged)


def merge_tag_results(summary: TagResult, fulltext: TagResult | None) -> TagResult:
    if fulltext is None:
        return summary

    summary_categories = split_semicolon_values(summary.risk_category)
    fulltext_categories = split_semicolon_values(fulltext.risk_category)
    strengths = dict(summary.risk_strengths)
    for category, strength in fulltext.risk_strengths.items():
        strengths[category] = max(strengths.get(category, 0.0), float(strength))

    topic = summary.topic
    sector_hint = summary.sector_hint
    if (
        fulltext.topic
        and fulltext.topic != "general market sentiment"
        and summary.topic == "general market sentiment"
    ):
        topic = fulltext.topic
        sector_hint = summary.sector_hint or fulltext.sector_hint

    added_risk = bool(set(fulltext_categories) - set(summary_categories))
    return TagResult(
        topic=topic,
        sector_hint=sector_hint,
        risk_category=merge_semicolon_values(summary.risk_category, fulltext.risk_category),
        risk_evidence_sentence=(
            fulltext.risk_evidence_sentence if added_risk else summary.risk_evidence_sentence
        ),
        risk_severity=max(summary.risk_severity, fulltext.risk_severity),
        risk_strengths=strengths,
    )


def article_text(record: dict[str, str]) -> str:
    fields = ["title", "summary", "body_text"] if record.get("body_text") else ["title", "summary", "content"]
    return join_sentence_parts(article_parts(record, fields))


def summary_article_text(record: dict[str, str]) -> str:
    return join_sentence_parts(article_parts(record, ["title", "summary", "content"]))


def resolve_mapping(record: dict[str, str], tags: TagResult) -> dict[str, str]:
    """A ticker subscription is a hint, not a mention in the article."""
    mapping = map_article(
        article_text(record), headline=record.get("title", ""), feed_tickers=record.get("tickers", "")
    )
    if (mapping["mapping_method"] == "unmapped" and tags.sector_hint
            and tags.topic not in {"cash flow", "dividend yield", "Fed decision"}):
        mapping.update(sector=tags.sector_hint, mapping_method="topic_hint", mapping_evidence=tags.topic)
    return mapping


def refresh_rules(record: dict[str, str]) -> bool:
    """Reapply deterministic rules without claiming to have rerun a model or reclustered."""
    if record.get("rules_revision") == PIPELINE_REVISION or record.get("processing_error"):
        return False
    if not record.get("title") or not record.get("p_neutral"):
        return False
    body = record.get("body_text", "")
    tags = merge_tag_results(
        tag_article(summary_article_text(record)), tag_article(body) if body else None
    )
    mapping = resolve_mapping(record, tags)
    for column in ("sector", "mapping_method", "mapping_evidence", "relevance_weight"):
        record[column] = mapping[column]
    saved = ArticleSentiment(
        p_positive=float(record.get("p_positive") or 0),
        p_negative=float(record.get("p_negative") or 0),
        p_neutral=float(record.get("p_neutral") or 0),
        sentiment_score=float(record.get("sentiment_score") or 0),
        model_confidence=float(record.get("model_confidence") or 0),
        evidence_sentence=record.get("evidence_sentence", ""), sentence_results=[],
    )
    risk = calculate_risk_intensity(tags.risk_category, saved, tags.risk_strengths)
    record.update(
        topic=tags.topic, risk_category=tags.risk_category,
        risk_evidence=tags.risk_evidence_sentence, risk_intensity=f"{risk:.1f}",
        rules_revision=PIPELINE_REVISION,
    )
    return True
