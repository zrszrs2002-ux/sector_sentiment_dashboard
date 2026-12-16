"""Topic and risk label detection.

The first version uses separate JSON keyword dictionaries. Results include
matched topics, risk categories, risk evidence sentences, and an optional
sector hint.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache

from src.config import (
    DICTIONARY_DIR,
    RISK_KEYWORD_SENTENCE_SCORE_MULTIPLIER,
    RISK_SEVERITY_WEIGHTS,
)
from src.keyword_matching import normalize_for_keyword_match


@dataclass
class TagResult:
    topic: str
    sector_hint: str
    risk_category: str
    risk_evidence_sentence: str
    risk_severity: int
    risk_strengths: dict[str, float]


@lru_cache(maxsize=1)
def load_topic_rules() -> list[dict]:
    path = DICTIONARY_DIR / "topic_keywords.json"
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)["topics"]
    except (OSError, KeyError, json.JSONDecodeError):
        return []


@lru_cache(maxsize=1)
def load_risk_rules() -> list[dict]:
    path = DICTIONARY_DIR / "risk_keywords.json"
    try:
        with path.open("r", encoding="utf-8") as file:
            rules = json.load(file)["risks"]
        for rule in rules:
            for field in ("keywords", "weak_keywords"):
                rule[field] = [normalize_for_keyword_match(term) for term in rule.get(field, [])]
        return rules
    except (OSError, KeyError, json.JSONDecodeError):
        return []


def split_sentences(text: str) -> list[str]:
    """Split sentences lightly without adding an nltk dependency for local runs."""
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if not compact:
        return []
    sentences = re.split(r"(?<=[.!?。！？])\s+", compact)
    return [sentence.strip() for sentence in sentences if sentence.strip()]


def keyword_hits(text: str, keywords: list[str]) -> int:
    lowered = text.lower()
    return sum(1 for keyword in keywords if keyword.lower() in lowered)


def choose_topic(text: str) -> tuple[str, str]:
    best_topic = "general market sentiment"
    best_sector_hint = ""
    best_score = 0
    for rule in load_topic_rules():
        score = keyword_hits(text, rule["keywords"])
        if score > best_score:
            best_score = score
            best_topic = rule["topic"]
            best_sector_hint = rule.get("sector_hint", "")
    return best_topic, best_sector_hint


_NEGATED = re.compile(
    r"\b(?:no|without|avoids?|avoided|not|not expecting|no signs? of|no evidence of|"
    r"no longer expects?|ruled out) (?:a |an |any |the )?$"
)


def _affirmed(sentence: str, term: str) -> bool:
    """Match whole phrases; a later affirmative mention can still trigger."""
    needle = f" {term} "
    pos = sentence.find(needle)
    while pos >= 0:
        if not _NEGATED.search(sentence[:pos + 1]):
            return True
        pos = sentence.find(needle, pos + 1)
    return False


def choose_risk(text: str) -> tuple[str, str, int, dict[str, float]]:
    """Return every triggered risk and its sentence-density intensity."""
    sentences = split_sentences(text)
    normalized = [f" {normalize_for_keyword_match(sentence)} " for sentence in sentences]
    document = " ".join(normalized)
    matches: list[tuple[str, str, int, float]] = []

    for rule in load_risk_rules():
        def hits(field: str) -> dict[str, set[int]]:
            found = {}
            for term in rule.get(field, []):
                if f" {term} " not in document:
                    continue
                indexes = {i for i, phrase in enumerate(normalized) if _affirmed(phrase, term)}
                if indexes:
                    found[term] = indexes
            return found

        triggered = hits("keywords")
        if not triggered:
            triggered = hits("weak_keywords")
            if len(triggered) < max(1, int(rule.get("min_distinct_hits", 1))):
                continue
        category = str(rule.get("risk_category", "")).strip()
        severity = RISK_SEVERITY_WEIGHTS.get(category)
        if not category or severity is None:
            continue
        hit_indices = set().union(*triggered.values())
        intensity = min(len(hit_indices) * RISK_KEYWORD_SENTENCE_SCORE_MULTIPLIER / len(sentences), 1.0)
        evidence = sentences[min(hit_indices)]
        matches.append((category, evidence, severity, intensity))

    categories = ";".join(match[0] for match in matches)
    evidence = matches[0][1] if matches else ""
    severity = max((match[2] for match in matches), default=0)
    strengths = {match[0]: match[3] for match in matches}
    return categories, evidence, severity, strengths


def tag_article(text: str) -> TagResult:
    topic, sector_hint = choose_topic(text)
    risk_category, risk_sentence, severity, risk_strengths = choose_risk(text)
    return TagResult(
        topic=topic,
        sector_hint=sector_hint,
        risk_category=risk_category,
        risk_evidence_sentence=risk_sentence,
        risk_severity=severity,
        risk_strengths=risk_strengths,
    )
