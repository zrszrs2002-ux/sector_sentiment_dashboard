"""Shared sector views. Display filters never alter the market used for ranks."""

import pandas as pd

from src.aggregation import attention_history_day_counts, sector_metrics
from src.config import ATTENTION_MIN_HISTORY_DAYS, WORKING_SET_DAYS
from src.daily_snapshots import load_sector_snapshots
from src.data_loader import analysis_window


WINDOW_LABELS = {1: "24 hours", 7: "7 days", WORKING_SET_DAYS: f"{WORKING_SET_DAYS} days"}


def sector_window(
    history: pd.DataFrame, end: pd.Timestamp, days: int, source: str,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Derive support, scores and the applicable attention basis at one cutoff."""
    articles = analysis_window(history, end, pd.Timedelta(days=days))
    snapshots = pd.DataFrame() if days == 1 else load_sector_snapshots(source)
    scores = sector_metrics(articles, data_source=source, attention_history=snapshots)
    scores = scores[scores["article_count"].gt(0)].copy()
    counts = attention_history_day_counts(source, snapshots, end)
    scores["attention_basis"] = [
        "24h rank" if days == 1 else
        "Historical" if counts[sector] >= ATTENTION_MIN_HISTORY_DAYS else "7d rank"
        for sector in scores["sector"]
    ]
    return articles, scores


def sector_ranking(
    current: pd.DataFrame, prior: pd.DataFrame, metric: str, min_events: int,
) -> pd.DataFrame:
    """Keep prior support visible, but suppress comparisons across incompatible bases."""
    rank = current[current["event_count"].ge(min_events)].copy()
    reference = prior.set_index("sector").reindex(rank["sector"])
    reference.index = rank.index
    rank["prior_events"] = reference["event_count"].astype("Int64")
    comparable = rank["prior_events"].ge(min_events).fillna(False)
    if metric == "attention":
        comparable &= rank["attention_basis"].eq(reference["attention_basis"])
    rank["previous"] = pd.to_numeric(reference[metric], errors="coerce").where(comparable)
    rank["change"] = rank[metric] - rank["previous"]
    return rank.sort_values([metric, "event_count", "sector"], ascending=[False, False, True])
