from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pandas as pd

from src.aggregation import market_coverage, market_from_sectors, sector_metrics
from src.config import BRIEF_WINDOW_HOURS, METRIC_COLUMNS, SECTORS, WORKING_SET_DAYS
from src.daily_snapshots import load_market_snapshots, load_sector_snapshots, select_snapshot_rows
from src.data_loader import analysis_window
from src.driver_analysis import macro_articles, top_driver_articles
from src.rss_sources import distinct_value_count


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_or_none(value: object) -> str | None:
    if pd.isna(value):
        return None
    try:
        return pd.Timestamp(value).tz_convert("UTC").isoformat()
    except (TypeError, ValueError):
        return None


def _round_metric(value: object) -> float:
    try:
        numeric = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if pd.isna(numeric):
        return 0.0
    return round(numeric, 1)


def _window_articles(df: pd.DataFrame, generated_at: datetime) -> tuple[pd.DataFrame, pd.Timestamp, pd.Timestamp]:
    end_ts = pd.Timestamp(generated_at).tz_convert("UTC")
    start_ts = end_ts - pd.Timedelta(hours=BRIEF_WINDOW_HOURS)
    if df.empty or "published_at" not in df:
        return df.head(0).copy(), start_ts, end_ts
    window = analysis_window(df, end_ts, end_ts - start_ts)
    return window, start_ts, end_ts


def _previous_market_snapshot(data_source: str, snapshot_date) -> dict[str, Any] | None:
    snapshots = load_market_snapshots(data_source)
    if snapshots.empty:
        return None
    previous = snapshots[snapshots["snapshot_date"] < snapshot_date]
    if previous.empty:
        return None
    latest_date = previous["snapshot_date"].max()
    selected = select_snapshot_rows(previous[previous["snapshot_date"].eq(latest_date)], [])
    return selected.iloc[-1].to_dict()


def _previous_sector_snapshots(data_source: str, snapshot_date) -> pd.DataFrame:
    snapshots = load_sector_snapshots(data_source)
    if snapshots.empty:
        return snapshots
    previous_dates = sorted(date for date in snapshots["snapshot_date"].dropna().unique() if date < snapshot_date)
    if not previous_dates:
        return snapshots.head(0)
    previous = snapshots[snapshots["snapshot_date"].eq(previous_dates[-1])].copy()
    return select_snapshot_rows(previous, ["sector"])


def _metric_deltas(current: dict[str, float | None], previous: dict[str, Any] | None) -> dict[str, float | None]:
    deltas: dict[str, float | None] = {}
    for metric in METRIC_COLUMNS:
        if previous is None or current.get(metric) is None or previous.get(metric) is None:
            deltas[metric] = None
        else:
            deltas[metric] = _round_metric(
                float(current.get(metric, 0) or 0) - float(previous.get(metric, 0) or 0)
            )
    return deltas


def _seven_day_positions(
    prior_days: list[dict[str, float | None]],
    current: dict[str, float | None],
) -> dict[str, str]:
    if len(prior_days) != 7:
        return {}
    history = pd.DataFrame(prior_days)
    labels: dict[str, str] = {}
    for metric in METRIC_COLUMNS:
        values = pd.to_numeric(history[metric], errors="coerce").dropna()
        if len(values) < 7 or current.get(metric) is None:
            continue
        current_value = float(current.get(metric, 0) or 0)
        lower_days = int((values < current_value).sum())
        higher_days = int((values > current_value).sum())
        if lower_days == 0 and higher_days == 0:
            labels[metric] = "roughly flat vs. the last 7 days"
        elif lower_days == 0:
            labels[metric] = "not higher than any of the last 7 days"
        elif lower_days == 7:
            labels[metric] = "higher than all of the last 7 days"
        else:
            labels[metric] = f"higher than {lower_days} of the last 7 days"
    return labels


def _sector_rankings(sector_df: pd.DataFrame) -> dict[str, list[dict[str, Any]]]:
    rankings: dict[str, list[dict[str, Any]]] = {}
    if sector_df.empty:
        return rankings
    sector_df = sector_df[sector_df["article_count"].gt(0)]
    for metric in METRIC_COLUMNS:
        rankings[metric] = [
            {
                "sector": str(row.get("sector", "")),
                "score": _round_metric(row.get(metric, 0)),
                "article_count": int(row.get("article_count", 0) or 0),
            }
            for row in sector_df.sort_values(metric, ascending=False).to_dict("records")
        ]
    return rankings


def _sector_movers(sector_df: pd.DataFrame, previous: pd.DataFrame) -> list[dict[str, Any]]:
    if sector_df.empty or previous.empty:
        return []
    previous_by_sector = select_snapshot_rows(previous, ["sector"]).set_index("sector")
    movers: list[dict[str, Any]] = []
    for row in sector_df.to_dict("records"):
        sector = str(row.get("sector", ""))
        if sector not in previous_by_sector.index:
            continue
        prev_row = previous_by_sector.loc[sector]
        if not row.get("article_count", 1) or not prev_row.get("article_count", 1):
            continue
        metric_changes = {
            metric: _round_metric(float(row.get(metric, 0) or 0) - float(prev_row.get(metric, 0) or 0))
            for metric in METRIC_COLUMNS
        }
        movers.append(
            {
                "sector": sector,
                "total_abs_delta": _round_metric(sum(abs(value) for value in metric_changes.values())),
                "metric_changes": metric_changes,
            }
        )
    return sorted(movers, key=lambda item: item["total_abs_delta"], reverse=True)[:5]


def _drivers(df: pd.DataFrame) -> list[dict[str, Any]]:
    if df.empty:
        return []
    drivers = top_driver_articles(df, limit=5)
    rows: list[dict[str, Any]] = []
    for row in drivers.to_dict("records"):
        evidence = row
        impact = row.get("impact_article", row)
        event_id = str(row.get("event_id", ""))
        if event_id and "content_level" in df and "event_id" in df:
            fulltext_members = df[
                df["event_id"].fillna("").astype(str).eq(event_id)
                & df["content_level"].fillna("").astype(str).eq("fulltext")
            ].copy()
            if not fulltext_members.empty:
                fulltext_members["_weight"] = pd.to_numeric(
                    fulltext_members.get("agg_weight", 0), errors="coerce"
                ).fillna(0)
                candidate = fulltext_members.sort_values("_weight", ascending=False).iloc[0]
                sentence = candidate.get("evidence_sentence")
                if pd.notna(sentence) and str(sentence).strip():
                    evidence = candidate
        rows.append(
            {
                "title": str(row.get("title", "")),
                "sector": str(row.get("sector", "")),
                "driver_reason": str(row.get("driver_reason", "")),
                "impact_title": str(impact.get("title", "")),
                "impact_url": str(impact.get("url", "")),
                "evidence_article_id": str(evidence.get("article_id", "")),
                "evidence_title": str(evidence.get("title", "")),
                "evidence_url": str(evidence.get("url", "")),
                "evidence_sentence": str(evidence.get("evidence_sentence", "")),
                "url": str(row.get("url", "")),
                "source_count": int(row.get("source_count", 0) or 0),
                "related_article_count": int(row.get("event_article_count", 1) or 1),
            }
        )
    return rows


def _topic_distribution(df: pd.DataFrame) -> list[dict[str, Any]]:
    if df.empty or "topic" not in df:
        return []
    topics = df["topic"].fillna("").astype(str).str.strip()
    counts = topics[topics.ne("")].value_counts().head(5)
    return [{"topic": str(topic), "article_count": int(count)} for topic, count in counts.items()]


def _risk_distribution(df: pd.DataFrame) -> dict[str, int]:
    if df.empty or "risk_category" not in df:
        return {}
    risks = df["risk_category"].fillna("").astype(str).str.split(";").explode().str.strip()
    counts = risks[risks.ne("")].value_counts().head(5)
    return {str(risk): int(count) for risk, count in counts.items()}


def _sector_sentiment_counts(df: pd.DataFrame) -> list[dict[str, Any]]:
    if df.empty or "sector" not in df or "sentiment_score" not in df:
        return [
            {"sector": sector, "positive_article_count": 0, "negative_article_count": 0}
            for sector in SECTORS
        ]
    scores = pd.to_numeric(df["sentiment_score"], errors="coerce").fillna(0)
    rows: list[dict[str, Any]] = []
    for sector in SECTORS:
        sector_scores = scores[df["sector"].astype(str).eq(sector)]
        rows.append(
            {
                "sector": sector,
                "positive_article_count": int((sector_scores > 0).sum()),
                "negative_article_count": int((sector_scores < 0).sum()),
            }
        )
    return rows


def _display_sector(value: object) -> str:
    sector = str(value or "").strip()
    return "Macro/Market" if sector in {"", "Unmapped"} else sector


def _sentiment_news_rows(df: pd.DataFrame, positive: bool) -> list[dict[str, str]]:
    if df.empty or "sentiment_score" not in df or "title" not in df:
        return []
    working = df.copy()
    working["_sentiment_score"] = pd.to_numeric(working["sentiment_score"], errors="coerce").fillna(0)
    working = working[working["_sentiment_score"].gt(0)] if positive else working[working["_sentiment_score"].lt(0)]
    working = working.sort_values("_sentiment_score", ascending=not positive)
    working = working.drop_duplicates(subset=["title"], keep="first").head(3)
    return [
        {
            "title": str(row.get("title", "")),
            "sector": _display_sector(row.get("sector", "")),
            "evidence_sentence": str(row.get("evidence_sentence", "")),
        }
        for row in working.to_dict("records")
        if str(row.get("title", "")).strip()
    ]


def _sentiment_extremes(df: pd.DataFrame) -> dict[str, list[dict[str, str]]]:
    return {
        "most_positive_top3": _sentiment_news_rows(df, positive=True),
        "most_negative_top3": _sentiment_news_rows(df, positive=False),
    }


def prior_observation(df: pd.DataFrame, end: pd.Timestamp) -> pd.Timestamp | None:
    """Find a non-overlapping earlier cutoff with actual news, inside the working set."""
    duration = pd.Timedelta(hours=BRIEF_WINDOW_HOURS)
    collected = df["collected_at"]
    published = df["published_at"]
    # The entire earlier window must fit; otherwise its first hours would be truncated.
    earliest = end - pd.Timedelta(days=WORKING_SET_DAYS) + duration
    valid = collected.between(earliest, end - duration) & published.le(collected)
    valid &= published.gt(collected - duration)
    if "processing_error" in df:
        valid &= df["processing_error"].fillna("").eq("")
    cutoff = collected[valid].max()
    return None if pd.isna(cutoff) else cutoff


def day_comparison(
    df: pd.DataFrame, data_source: str, end: pd.Timestamp, *, history_days: int = 1,
    baseline_end: pd.Timestamp | None = None,
) -> dict[str, Any]:
    """Use adjacent windows unless the viewer explicitly selects a previous collection.

    Each window only includes articles already collected at that cutoff. Daily
    sector attention is ranked within the day, not against 7-day rolling volumes.
    """
    history = load_market_snapshots(data_source)
    duration = pd.Timedelta(hours=BRIEF_WINDOW_HOURS)
    if baseline_end is not None and (history_days != 1 or baseline_end > end - duration):
        raise ValueError("A custom comparison requires two non-overlapping windows.")
    days = []
    for offset in range(history_days + 1):
        current_end = baseline_end if offset and baseline_end is not None else end - offset * duration
        articles, _, _ = _window_articles(df, current_end)
        if offset and articles.empty:
            break
        sectors = sector_metrics(articles, attention_history=pd.DataFrame())
        coverage = market_coverage(articles, current_end, history, data_source)
        scores = market_from_sectors(sectors, coverage["attention"])
        days.append((articles, sectors, scores, coverage))
        if articles.empty or not sectors["article_count"].gt(0).any():
            break

    articles, sectors, scores, coverage = days[0]
    previous = days[1] if len(days) > 1 else None
    previous_sectors = previous[1] if previous else sectors.head(0)
    current_names = set(sectors.loc[sectors["article_count"].gt(0), "sector"])
    previous_names = set(previous_sectors.loc[previous_sectors["article_count"].gt(0), "sector"])
    shared = current_names & previous_names
    deltas = _metric_deltas(scores, previous[2] if previous else None)
    if not shared:
        # Attention measures market-wide event volume, not a sector average.
        deltas = {key: value if key == "attention" else None for key, value in deltas.items()}
    return {
        "articles": articles,
        "sectors": sectors,
        "scores": scores,
        "coverage": coverage,
        "previous_count": len(previous[0]) if previous else 0,
        "baseline_end": baseline_end if baseline_end is not None else end - duration,
        "previous_sectors": previous_sectors,
        "shared_sectors": sorted(shared),
        "gained_sectors": sorted(current_names - previous_names),
        "lost_sectors": sorted(previous_names - current_names),
        "deltas": deltas,
        "movers": _sector_movers(sectors, previous[1]) if previous else [],
        "positions": _seven_day_positions([row[2] for row in days[1:]], scores),
    }


def build_brief_payload(df: pd.DataFrame, data_source: str, generated_at: datetime | None = None) -> dict[str, Any]:
    generated_at = generated_at or _utc_now()
    window_end = pd.Timestamp(generated_at).tz_convert("UTC")
    window_start = window_end - pd.Timedelta(hours=BRIEF_WINDOW_HOURS)
    comparison = day_comparison(df, data_source, window_end, history_days=7)
    window_df = comparison["articles"]
    sector_df = comparison["sectors"]
    macro_df = macro_articles(window_df).sort_values("published_at", ascending=False)

    valid_times = window_df["published_at"].dropna() if "published_at" in window_df else pd.Series(dtype="datetime64[ns, UTC]")
    latest_collected = window_df["collected_at"].max() if "collected_at" in window_df and not window_df.empty else pd.NaT
    snapshot_id = f"{data_source}|{_iso_or_none(latest_collected) or 'no-collected-at'}|{len(window_df)}"

    market_payload: dict[str, Any] = {
        "scores": {
            key: _round_metric(value) if value is not None else None
            for key, value in comparison["scores"].items()
        },
        "delta_vs_previous_day": comparison["deltas"],
        "previous_window_article_count": comparison["previous_count"],
    }
    seven_day_positions = comparison["positions"]
    if seven_day_positions:
        market_payload["seven_day_position"] = seven_day_positions

    return {
        "generated_at": generated_at.astimezone(UTC).isoformat(timespec="seconds"),
        "data_window": {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "hours": BRIEF_WINDOW_HOURS,
        },
        "snapshot_id": snapshot_id,
        "data_source": data_source,
        "market": market_payload,
        "sectors": {
            "rankings": _sector_rankings(sector_df),
            "movers": comparison["movers"],
        },
        "top_drivers": _drivers(window_df),
        "topic_distribution_top5": _topic_distribution(window_df),
        "sector_sentiment_counts": _sector_sentiment_counts(window_df),
        "sentiment_extremes": _sentiment_extremes(window_df),
        "risk_distribution_top5": _risk_distribution(window_df),
        "unmapped_macro_titles": macro_df["title"].dropna().astype(str).head(5).tolist()
        if "title" in macro_df
        else [],
        "coverage": {
            "event_count": comparison["coverage"]["event_count_24h"],
            "article_count": int(len(window_df)),
            "source_count": distinct_value_count(
                window_df["publisher"] if "publisher" in window_df else window_df.get("source", []),
                window_df.get("source", []),
            ),
            "time_range": {
                "min_published_at": _iso_or_none(valid_times.min()) if not valid_times.empty else None,
                "max_published_at": _iso_or_none(valid_times.max()) if not valid_times.empty else None,
            },
            "data_source": data_source,
        },
    }
