"""Company, ticker, and sector mapping.

The first version uses JSON dictionaries, alias matching, and a ticker regex.
If an article contains no identifiable company, it falls back to sector-keyword mapping.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from functools import lru_cache

from src.config import DICTIONARY_DIR, RELEVANCE_WEIGHTS
from src.keyword_matching import normalize_for_keyword_match


WORD_BOUNDARY_TEMPLATE = r"(?<![A-Za-z0-9]){term}(?![A-Za-z0-9])"


@lru_cache(maxsize=1)
def load_company_mapping() -> dict:
    path = DICTIONARY_DIR / "company_sector_mapping.json"
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except (OSError, json.JSONDecodeError):
        return {"companies": [], "sector_keywords": {}}


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def contains_term(text: str, term: str, ignore_case: bool = True) -> bool:
    escaped = re.escape(term)
    pattern = WORD_BOUNDARY_TEMPLATE.format(term=escaped)
    flags = re.IGNORECASE if ignore_case else 0
    return re.search(pattern, text, flags=flags) is not None


def detect_companies(text: str) -> list[dict[str, str]]:
    """Identify companies and tickers mentioned in text."""
    normalized_text = normalize_text(text)
    lowered = normalized_text.lower()
    mapping = load_company_mapping()
    matches: list[dict[str, str]] = []

    for item in mapping["companies"]:
        alias_hit = any(
            alias.lower() in lowered and contains_term(normalized_text, alias)
            for alias in item["aliases"]
        )
        ticker = item["ticker"]
        # 'T', 'C', 'O', 'SO' and the Dow index occur in ordinary prose.
        if len(ticker) == 1 or ticker in {"SO", "DOW", "COST"}:
            ticker_hit = ticker in normalized_text and bool(re.search(
                rf"(?:\$|\(|(?:NYSE|NASDAQ):\s*){ticker}\b", normalized_text
            ))
            if ticker == "DOW" and re.search(r"\bDOW['’]s\b", normalized_text):
                ticker_hit = True
        else:
            ticker_hit = ticker in normalized_text and contains_term(normalized_text, ticker, ignore_case=False)
        if alias_hit or ticker_hit:
            matches.append(
                {
                    "company": item["company"],
                    "ticker": item["ticker"],
                    "sector": item["sector"],
                    "match_type": "ticker_or_company" if ticker_hit else "company",
                }
            )

    return matches


def _keyword_match(text: str) -> tuple[str, str]:
    haystack = f" {normalize_for_keyword_match(text)} "
    hits = {
        sector: [word for word in words if f" {word.lower()} " in haystack]
        for sector, words in load_company_mapping()["sector_keywords"].items()
    }
    best = max(map(len, hits.values()), default=0)
    winners = [sector for sector, words in hits.items() if len(words) == best]
    if best and len(winners) == 1:
        return winners[0], "; ".join(hits[winners[0]])
    return "", ""


def infer_sector_from_keywords(text: str) -> str:
    return _keyword_match(text)[0]


def map_article(text: str, *, feed_tickers: str = "", headline: str = "") -> dict[str, str]:
    """Return an article's company, ticker, sector, and relevance weight."""
    company_matches = detect_companies(text)
    if company_matches:
        headline_matches = detect_companies(headline) if headline and len(company_matches) > 1 else []
        focus = headline_matches or company_matches
        # An analyst commenting on another company is not the subject. Do not
        # apply this to peer comparisons or bank-only headlines.
        if len(focus) > 1 and re.search(
            r"\b(analysts?|rates|upgrades?|downgrades?|price target|outlook|bullish|bearish|"
            r"signal|rating|says|recommends?)\b", headline, re.I
        ):
            subjects = [item for item in focus if item["sector"] != "Financials"]
            if len(subjects) == 1:
                focus = subjects
        sector_counts = Counter(match["sector"] for match in focus)
        top = sector_counts.most_common()
        sector = top[0][0] if len(top) == 1 or top[0][1] > top[1][1] else "Unmapped"
        companies = sorted({match["company"] for match in company_matches})
        tickers = sorted({match["ticker"] for match in company_matches})
        return {
            "companies": ";".join(companies),
            "tickers": ";".join(tickers),
            "sector": sector,
            "mapping_method": "company_or_ticker" if sector != "Unmapped" else "ambiguous",
            "mapping_evidence": "; ".join(item["ticker"] for item in focus),
            "relevance_weight": str(RELEVANCE_WEIGHTS["company_or_ticker"] if sector != "Unmapped" else 0.5),
        }

    inferred_sector, keywords = _keyword_match(headline) if headline else ("", "")
    if not inferred_sector:
        inferred_sector, keywords = _keyword_match(text)
    if inferred_sector:
        return {
            "companies": "",
            "tickers": "",
            "sector": inferred_sector,
            "mapping_method": "topic_only",
            "mapping_evidence": keywords,
            "relevance_weight": str(RELEVANCE_WEIGHTS["topic_only"]),
        }

    tickers = {ticker.strip().upper() for ticker in feed_tickers.split(";") if ticker.strip()}
    feed_sectors = {
        item["sector"] for item in load_company_mapping()["companies"] if item["ticker"] in tickers
    }
    if len(feed_sectors) == 1:
        return {
            "companies": "", "tickers": "", "sector": next(iter(feed_sectors)),
            "mapping_method": "feed_only", "mapping_evidence": "; ".join(sorted(tickers)),
            "relevance_weight": str(RELEVANCE_WEIGHTS["feed_only"]),
        }

    return {
        "companies": "",
        "tickers": "",
        "sector": "Unmapped",
        "mapping_method": "unmapped",
        "mapping_evidence": "",
        "relevance_weight": "0.5",
    }
