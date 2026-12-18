from pathlib import Path

import numpy as np
import pandas as pd
from pandas.errors import EmptyDataError, ParserError

from src.article_rules import refresh_rules
from src.finance_scope import financial_frame
from src.config import (
    DATA_DIR,
    DEMO_PROCESSED_ARTICLES_PATH,
    EXPECTED_ARTICLE_COLUMNS,
    FORMULA_COMPONENT_COLUMNS,
    PIPELINE_REVISION,
    REAL_PROCESSED_ARTICLES_PATH,
    TIME_DECAY_TAU_HOURS,
    WORKING_SET_DAYS,
)


REAL_DATA_LABEL = "Real news"
DEMO_DATA_LABEL = "Demo data"


def empty_articles_df() -> pd.DataFrame:
    return pd.DataFrame(columns=EXPECTED_ARTICLE_COLUMNS)


def _read_articles(data_path: Path) -> pd.DataFrame:
    """Load article data and normalize timestamp, numeric, and Boolean fields."""
    try:
        df = pd.read_csv(data_path)
    except (FileNotFoundError, OSError, EmptyDataError, ParserError, UnicodeDecodeError):
        return empty_articles_df()

    missing_columns = [col for col in EXPECTED_ARTICLE_COLUMNS if col not in df.columns]
    if missing_columns:
        for column in missing_columns:
            df[column] = ""
    df = df.reindex(columns=EXPECTED_ARTICLE_COLUMNS)

    for column in ["published_at", "collected_at"]:
        df[column] = pd.to_datetime(df[column], utc=True, errors="coerce", format="mixed")

    numeric_columns = [
        "p_positive",
        "p_neutral",
        "p_negative",
        *FORMULA_COMPONENT_COLUMNS,
        "sentiment_score",
        "optimism",
        "fear",
        "uncertainty",
        "attention",
        "attention_weight",
        "disagreement",
        "disagreement_input",
        "risk_intensity",
        "model_confidence",
        "relevance_weight",
        "time_weight",
        "source_weight",
        "agg_weight",
        "dedup_factor",
        "source_count",
    ]
    for column in numeric_columns:
        df[column] = pd.to_numeric(df[column], errors="coerce").fillna(0)

    df["is_duplicate"] = df["is_duplicate"].astype(str).str.lower().isin(["true", "1", "yes"])
    df["rescored"] = df["rescored"].astype(str).str.lower().isin(["true", "1", "yes"])
    if data_path == REAL_PROCESSED_ARTICLES_PATH:
        legacy = df["rules_revision"].fillna("").ne(PIPELINE_REVISION)
        if legacy.any():
            rows = df[legacy].fillna("").astype(str).to_dict("records")
            for record in rows:
                refresh_rules(record)
            updated = pd.DataFrame(rows, index=df.index[legacy])
            for field in ("sector", "topic", "mapping_method", "mapping_evidence", "risk_category",
                          "risk_evidence", "rules_revision", "relevance_weight", "risk_intensity"):
                values = updated[field]
                if field in {"relevance_weight", "risk_intensity"}:
                    values = pd.to_numeric(values, errors="coerce").fillna(0)
                df.loc[legacy, field] = values
            df.loc[legacy, "agg_weight"] = df.loc[legacy, [
                "time_weight", "relevance_weight", "dedup_factor", "source_weight"
            ]].prod(axis=1)
    df["sentiment_engine"] = df["sentiment_engine"].fillna("").replace("", "legacy / unknown")
    return df


def replay_time(df: pd.DataFrame) -> pd.Timestamp:
    """Anchor an archived view to its last observation, not the computer clock."""
    collected = df["collected_at"].max()
    return df["published_at"].max() if pd.isna(collected) else collected


def collection_cutoffs(df: pd.DataFrame, now: pd.Timestamp) -> list[pd.Timestamp]:
    """Latest usable observation on each UTC day, newest first. Not publication dates."""
    if df.empty:
        return []
    collected = df["collected_at"]
    published = df["published_at"]
    usable = collected.le(now) & published.le(collected) & (
        published > collected - pd.Timedelta(days=WORKING_SET_DAYS)
    )
    if "processing_error" in df:
        usable &= df["processing_error"].fillna("").eq("")
    times = collected[usable]
    return times.groupby(times.dt.normalize()).max().sort_values(ascending=False).tolist()


def analysis_window(
    df: pd.DataFrame, end: pd.Timestamp, duration: pd.Timedelta
) -> pd.DataFrame:
    """Articles known by end, in (end - duration, end]. Never mutate stored weights."""
    if df.empty:
        return df.copy()
    published = pd.to_datetime(df["published_at"], errors="coerce", utc=True, format="mixed")
    collected = pd.to_datetime(df["collected_at"], errors="coerce", utc=True, format="mixed")
    mask = published.gt(end - duration) & published.le(end) & collected.le(end)
    if "processing_error" in df:
        mask &= df["processing_error"].fillna("").eq("")
    result = df.loc[mask].copy()
    result["published_at"] = published[mask]
    result["collected_at"] = collected[mask]
    hours = (end - result["published_at"]).dt.total_seconds() / 3600
    decay = np.exp(-hours / TIME_DECAY_TAU_HOURS)
    factors = ["relevance_weight", "source_weight", "dedup_factor"]
    if all(column in result for column in factors):
        base = result[factors].apply(pd.to_numeric, errors="coerce").prod(axis=1, min_count=3)
        result["agg_weight"] = (decay * base).where(base.notna(), result.get("agg_weight", 0.0))
    elif "agg_weight" in result:
        # Old imports may only have the collection-time aggregate.
        elapsed = (end - result["collected_at"]).dt.total_seconds() / 3600
        result["agg_weight"] = result["agg_weight"] * np.exp(-elapsed / TIME_DECAY_TAU_HOURS)
    result["time_weight"] = decay
    result.attrs["as_of"] = end.isoformat()
    return result


def filter_working_set(
    df: pd.DataFrame, load_all_history: bool = False, *, replay: bool = False
) -> pd.DataFrame:
    if load_all_history or df.empty or "published_at" not in df:
        return df
    end = replay_time(df) if replay else pd.Timestamp.now(tz="UTC")
    return analysis_window(df, end, pd.Timedelta(days=WORKING_SET_DAYS))


def load_demo_articles(load_all_history: bool = False) -> pd.DataFrame:
    """Load raw demo-news data."""
    return filter_working_set(_read_articles(DATA_DIR / "demo_articles.csv"), load_all_history, replay=True)


def load_processed_articles(load_all_history: bool = False) -> pd.DataFrame:
    """Load news data after UTC normalization and duplicate marking."""
    return filter_working_set(_read_articles(DEMO_PROCESSED_ARTICLES_PATH), load_all_history, replay=True)


def load_real_articles(load_all_history: bool = False) -> pd.DataFrame:
    """Load real-news data collected and processed from RSS."""
    if not REAL_PROCESSED_ARTICLES_PATH.exists() or REAL_PROCESSED_ARTICLES_PATH.stat().st_size == 0:
        return empty_articles_df()
    real_df = _read_articles(REAL_PROCESSED_ARTICLES_PATH)
    return filter_working_set(real_df, load_all_history)


def has_real_articles() -> bool:
    """Return whether processed real-news output exists and contains at least one row."""
    if not REAL_PROCESSED_ARTICLES_PATH.exists() or REAL_PROCESSED_ARTICLES_PATH.stat().st_size == 0:
        return False
    try:
        preview = pd.read_csv(REAL_PROCESSED_ARTICLES_PATH, nrows=1)
    except (OSError, EmptyDataError, ParserError, UnicodeDecodeError):
        return False
    return not preview.empty


def load_articles(
    source_mode: str = REAL_DATA_LABEL,
    prefer_processed: bool = True,
    load_all_history: bool = False,
) -> pd.DataFrame:
    """Shared page loader: select demo or real-news data from the sidebar mode."""
    if source_mode == REAL_DATA_LABEL:
        return financial_frame(load_real_articles(load_all_history=load_all_history))

    if prefer_processed and DEMO_PROCESSED_ARTICLES_PATH.exists() and DEMO_PROCESSED_ARTICLES_PATH.stat().st_size > 0:
        processed_df = load_processed_articles(load_all_history=load_all_history)
        if not processed_df.empty:
            return processed_df
    return load_demo_articles(load_all_history=load_all_history)
