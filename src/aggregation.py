from __future__ import annotations

import numpy as np
import pandas as pd
from pandas.errors import EmptyDataError, ParserError

from src.config import (
    ATTENTION_GROWTH_LOOKBACK_DAYS,
    ATTENTION_MIN_HISTORY_DAYS,
    ATTENTION_WINDOW_DAYS,
    DISAGREEMENT_METHOD,
    DISAGREEMENT_PAIRWISE_NORMALIZATION,
    DISAGREEMENT_POLARITY_THRESHOLD,
    METRIC_COLUMNS,
    PIPELINE_REVISION,
    SECTOR_DAILY_SCORES_PATH,
    SECTORS,
)
from src.rss_sources import distinct_value_count
from src.scoring import ARTICLE_FORMULA_TERMS, WeightGroup, resolve_weights


WEIGHT_COLUMN = "agg_weight"


def safe_weights(df: pd.DataFrame) -> pd.Series:
    """Return usable aggregation weights, falling back to equal weights."""
    if WEIGHT_COLUMN not in df.columns:
        return pd.Series(1.0, index=df.index)

    weights = pd.to_numeric(df[WEIGHT_COLUMN], errors="coerce").fillna(0).clip(lower=0)
    if float(weights.sum()) <= 0:
        return pd.Series(1.0, index=df.index)
    return weights


def weighted_mean(values: pd.Series, weights: pd.Series) -> float:
    clean_values = pd.to_numeric(values, errors="coerce").fillna(0)
    clean_weights = weights.reindex(clean_values.index).fillna(0)
    total_weight = float(clean_weights.sum())
    if total_weight <= 0:
        return float(clean_values.mean()) if len(clean_values) else 0.0
    return float((clean_values * clean_weights).sum() / total_weight)


def weighted_std(values: pd.Series, weights: pd.Series) -> float:
    """Calculate weighted population standard deviation; n < 2 returns zero."""
    clean_values = pd.to_numeric(values, errors="coerce").fillna(0)
    if len(clean_values) < 2:
        return 0.0

    clean_weights = weights.reindex(clean_values.index).fillna(0)
    total_weight = float(clean_weights.sum())
    if total_weight <= 0:
        return float(clean_values.std(ddof=0))

    mean_value = weighted_mean(clean_values, clean_weights)
    variance = float((clean_weights * (clean_values - mean_value) ** 2).sum() / total_weight)
    return float(np.sqrt(max(variance, 0.0)))


def weighted_quantile(values: pd.Series, weights: pd.Series, quantile: float) -> float:
    """Return a right-continuous weighted quantile with safe equal-weight fallback."""
    clean_values = pd.to_numeric(values, errors="coerce").fillna(0)
    if clean_values.empty:
        return 0.0
    clean_weights = weights.reindex(clean_values.index).fillna(0).clip(lower=0)
    if float(clean_weights.sum()) <= 0:
        return float(clean_values.quantile(quantile))
    ordered = pd.DataFrame({"value": clean_values, "weight": clean_weights}).sort_values("value")
    target = float(np.clip(quantile, 0.0, 1.0)) * float(ordered["weight"].sum())
    position = int(np.searchsorted(ordered["weight"].cumsum().to_numpy(), target, side="left"))
    return float(ordered.iloc[min(position, len(ordered) - 1)]["value"])


def event_keys(df: pd.DataFrame) -> pd.Series:
    """Resolve missing event IDs without combining unrelated anonymous articles."""
    def identifiers(field: str) -> pd.Series:
        if field not in df:
            return pd.Series("", index=df.index, dtype=str)
        return df[field].fillna("").astype(str).str.strip()

    events, articles = identifiers("event_id"), identifiers("article_id")
    keys = events.where(events.ne(""), articles)
    missing = keys.eq("")
    if missing.any():
        prefix = "unidentified-"
        while keys.str.startswith(prefix).any():
            prefix += "-"
        keys.loc[missing] = [f"{prefix}{i}" for i in np.flatnonzero(missing)]
    return keys


def event_representatives(df: pd.DataFrame) -> pd.DataFrame:
    """Keep one highest-aggregation-weight article per event for event-level risk."""
    if df.empty:
        return df.copy()
    working = df.copy()
    working["_event_key"] = event_keys(working)
    working["_event_weight"] = safe_weights(working)
    working["_event_article_id"] = working.get("article_id", working["_event_key"]).fillna("").astype(str)
    representatives = working.sort_values(
        ["_event_key", "_event_weight", "_event_article_id"],
        ascending=[True, False, True],
        kind="stable",
    ).drop_duplicates("_event_key", keep="first")
    return representatives.drop(
        columns=["_event_key", "_event_weight", "_event_article_id"],
        errors="ignore",
    ).reset_index(drop=True)


def distinct_publisher_count(df: pd.DataFrame) -> int:
    sources = df.get("source", [])
    return distinct_value_count(df.get("publisher", sources), sources)


def weighted_pairwise_absolute_distance(
    sentiment_scores: pd.Series,
    weights: pd.Series,
    normalization: float = DISAGREEMENT_PAIRWISE_NORMALIZATION,
) -> float:
    """Return normalized weighted mean pairwise absolute sentiment distance."""
    scores = pd.to_numeric(sentiment_scores, errors="coerce").fillna(0).to_numpy(dtype=float)
    clean_weights = weights.reindex(sentiment_scores.index).fillna(0).clip(lower=0).to_numpy(dtype=float)
    if len(scores) < 2:
        return 0.0
    # Once sorted, |s_j - s_i| = s_j - s_i for i < j. Exclusive prefix
    # sums fold every earlier pair into one term with O(n) working memory.
    order = np.argsort(scores, kind="stable")
    scores, clean_weights = scores[order], clean_weights[order]
    prior_weight = np.cumsum(clean_weights)[:-1]
    prior_score = np.cumsum(clean_weights * scores)[:-1]
    pair_weight_sum = np.dot(clean_weights[1:], prior_weight)
    weighted_distance_sum = np.dot(clean_weights[1:], scores[1:] * prior_weight - prior_score)
    denominator = float(normalization) * pair_weight_sum
    if denominator <= 0:
        return 0.0
    return float(np.clip(weighted_distance_sum / denominator, 0.0, 1.0))


def disagreement_score(
    sentiment_scores: pd.Series,
    weights: pd.Series,
    resolved_weights: WeightGroup,
) -> float:
    if len(sentiment_scores) < 2:
        return 0.0
    if DISAGREEMENT_METHOD == "legacy_std_mix":
        sentiment_std = float(np.clip(weighted_std(sentiment_scores, weights), 0, 1))
        mix = polarity_mix(sentiment_scores, weights)
        disagreement_weights = resolved_weights["disagreement"]
        return float(
            np.clip(
                100
                * (
                    disagreement_weights["weighted_std"] * sentiment_std
                    + disagreement_weights["polarity_mix"] * mix
                ),
                0,
                100,
            )
        )
    if DISAGREEMENT_METHOD == "pairwise_distance":
        return 100 * weighted_pairwise_absolute_distance(sentiment_scores, weights)
    raise ValueError(f"Unsupported DISAGREEMENT_METHOD: {DISAGREEMENT_METHOD}")


def apply_article_formula(df: pd.DataFrame, weights: WeightGroup | None = None) -> pd.DataFrame:
    """Recalculate O/F/U from persisted probabilities and components only."""
    if df.empty:
        return df.copy()
    recalculated = df.copy()
    resolved = resolve_weights(weights)
    for metric, terms in ARTICLE_FORMULA_TERMS.items():
        score = np.zeros(len(df), dtype=float)
        for term in terms:
            coefficient = resolved[metric][term]
            if term in df and coefficient:
                values = pd.to_numeric(df[term], errors="coerce").to_numpy(dtype=float, na_value=0.0)
                score += coefficient * np.where(np.isfinite(values), values, 0.0)
        recalculated[metric] = np.clip(score, 0.0, 1.0) * 100
    return recalculated


def rank_percentile_scale(weighted_volume: pd.Series) -> pd.Series:
    """Map cross-sector average ranks to 0-100 without endpoint pileups."""
    if weighted_volume.empty:
        return weighted_volume
    ranks = weighted_volume.rank(method="average", ascending=True)
    sector_count = len(weighted_volume)
    return 100 * (ranks - 0.5) / sector_count


def attention_window(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    working = df.copy()
    working["published_at"] = pd.to_datetime(working["published_at"], utc=True, errors="coerce")
    working["collected_at"] = pd.to_datetime(working["collected_at"], utc=True, errors="coerce")
    reference_time = pd.Timestamp(working.attrs.get("as_of", working["collected_at"].max()))
    if pd.isna(reference_time):
        reference_time = working["published_at"].max()
    if pd.isna(reference_time):
        return working
    window_start = reference_time - pd.Timedelta(days=ATTENTION_WINDOW_DAYS)
    return working[working["published_at"].between(window_start, reference_time, inclusive="right")].copy()


def attention_volume_by_sector(df: pd.DataFrame) -> pd.Series:
    current_window = attention_window(df)
    if current_window.empty:
        return pd.Series(0.0, index=SECTORS, dtype=float)
    current_window["_weighted_news_volume"] = safe_weights(current_window)
    return (
        current_window.groupby("sector")["_weighted_news_volume"]
        .sum()
        .reindex(SECTORS, fill_value=0.0)
        .astype(float)
    )


def _read_attention_history(data_source: str | None) -> pd.DataFrame:
    if not data_source or not SECTOR_DAILY_SCORES_PATH.exists():
        return pd.DataFrame()
    try:
        history = pd.read_csv(SECTOR_DAILY_SCORES_PATH)
    except (OSError, EmptyDataError, ParserError, UnicodeDecodeError):
        return pd.DataFrame()
    if "data_source" not in history or "sector" not in history or "snapshot_date" not in history:
        return pd.DataFrame()
    return history


def _prepare_attention_history(
    history: pd.DataFrame, data_source: str | None = None, as_of: pd.Timestamp | None = None
) -> pd.DataFrame:
    if history.empty:
        return pd.DataFrame(columns=["snapshot_date", "sector", "attention_volume"])
    required_columns = {"snapshot_date", "sector"}
    if not required_columns.issubset(history.columns):
        return pd.DataFrame(columns=["snapshot_date", "sector", "attention_volume"])
    prepared = history.copy()
    if data_source and "data_source" in prepared:
        prepared = prepared[prepared["data_source"].eq(data_source)].copy()
    if "pipeline_revision" in prepared:
        prepared = prepared[prepared["pipeline_revision"].eq(PIPELINE_REVISION)].copy()
    prepared["snapshot_date"] = pd.to_datetime(prepared["snapshot_date"], errors="coerce")
    article_count = pd.to_numeric(
        prepared.get("article_count", pd.Series(0, index=prepared.index)), errors="coerce"
    ).fillna(0)
    if "attention_volume" not in prepared:
        prepared["attention_volume"] = article_count
    else:
        prepared["attention_volume"] = pd.to_numeric(
            prepared["attention_volume"], errors="coerce"
        ).fillna(article_count)
    prepared = prepared.dropna(subset=["snapshot_date", "attention_volume"])
    cutoff = pd.Timestamp(as_of) if as_of is not None else pd.Timestamp.now(tz="UTC")
    prepared = prepared[prepared["snapshot_date"].dt.date < cutoff.date()]
    order = ["snapshot_date"] + (["snapshot_timestamp"] if "snapshot_timestamp" in prepared else [])
    return prepared.sort_values(order).drop_duplicates(["snapshot_date", "sector"], keep="last")


def attention_history_day_counts(
    data_source: str | None = None,
    history: pd.DataFrame | None = None,
    as_of: pd.Timestamp | None = None,
) -> dict[str, int]:
    prepared = _prepare_attention_history(
        history if history is not None else _read_attention_history(data_source), data_source, as_of
    )
    if prepared.empty:
        return {sector: 0 for sector in SECTORS}
    return {
        sector: int(prepared[prepared["sector"].astype(str).eq(sector)]["snapshot_date"].nunique())
        for sector in SECTORS
    }


def empirical_cdf(value: float, history_values: pd.Series) -> float:
    clean = pd.to_numeric(history_values, errors="coerce").dropna()
    if clean.empty:
        return 0.0
    return float((clean <= value).mean())


def growth_series(volumes: pd.Series) -> pd.Series:
    clean = pd.to_numeric(volumes, errors="coerce").dropna().reset_index(drop=True)
    values: list[float] = []
    for index in range(ATTENTION_GROWTH_LOOKBACK_DAYS, len(clean)):
        previous = clean.iloc[index - ATTENTION_GROWTH_LOOKBACK_DAYS : index]
        previous_mean = float(previous.mean())
        values.append((float(clean.iloc[index]) - previous_mean) / (previous_mean + 1.0))
    return pd.Series(values, dtype=float)


def attention_by_sector(
    df: pd.DataFrame,
    weights: WeightGroup | None = None,
    data_source: str | None = None,
    history: pd.DataFrame | None = None,
) -> dict[str, float]:
    """Use own-history ECDF after 30 days; otherwise use cross-sectional cold start."""
    if df.empty:
        return {sector: 0.0 for sector in SECTORS}

    resolved = resolve_weights(weights)
    current_volume = attention_volume_by_sector(df)
    cold_scores = rank_percentile_scale(current_volume)
    prepared_history = _prepare_attention_history(
        history if history is not None else _read_attention_history(data_source),
        data_source,
        df.attrs.get("as_of"),
    )
    scores = {sector: float(cold_scores.get(sector, 0.0)) for sector in SECTORS}
    switched_sectors: list[str] = []

    for sector in SECTORS:
        sector_history = prepared_history[prepared_history["sector"].astype(str).eq(sector)].copy()
        if sector_history["snapshot_date"].nunique() < ATTENTION_MIN_HISTORY_DAYS:
            continue
        volumes = sector_history.sort_values("snapshot_date")["attention_volume"]
        volume_ecdf = empirical_cdf(float(current_volume.get(sector, 0.0)), volumes)
        previous = volumes.tail(ATTENTION_GROWTH_LOOKBACK_DAYS)
        previous_mean = float(previous.mean())
        current_growth = (float(current_volume.get(sector, 0.0)) - previous_mean) / (previous_mean + 1.0)
        growth_ecdf = empirical_cdf(current_growth, growth_series(volumes))
        attention_weights = resolved["attention"]
        scores[sector] = float(
            np.clip(
                100
                * (
                    attention_weights["volume_ecdf"] * volume_ecdf
                    + attention_weights["growth_ecdf"] * growth_ecdf
                ),
                0,
                100,
            )
        )
        switched_sectors.append(sector)

    if switched_sectors:
        print(
            "Attention switched to its own historical ECDF + growth-rate path: "
            + ", ".join(switched_sectors)
            + f" (at least {ATTENTION_MIN_HISTORY_DAYS} days of history)."
        )
    return scores


def polarity_mix(
    sentiment_scores: pd.Series,
    weights: pd.Series,
    threshold: float = DISAGREEMENT_POLARITY_THRESHOLD,
) -> float:
    scores = pd.to_numeric(sentiment_scores, errors="coerce").fillna(0)
    clean_weights = weights.reindex(scores.index).fillna(0)
    total_weight = float(clean_weights.sum())
    if len(scores) < 2 or total_weight <= 0:
        return 0.0
    positive_share = float(clean_weights[scores > threshold].sum() / total_weight)
    negative_share = float(clean_weights[scores < -threshold].sum() / total_weight)
    return 2 * min(positive_share, negative_share)


def sector_metrics(
    df: pd.DataFrame,
    weights: WeightGroup | None = None,
    data_source: str | None = None,
    attention_history: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Calculate sector metrics with one formula implementation and supplied weights."""
    if df.empty:
        return pd.DataFrame(columns=["sector", "article_count", "event_count", "publisher_count", *METRIC_COLUMNS])

    resolved = resolve_weights(weights)
    working = apply_article_formula(df, resolved)
    attention_scores = attention_by_sector(
        working,
        resolved,
        data_source=data_source,
        history=attention_history,
    )
    rows: list[dict[str, float | str | int]] = []

    for sector in SECTORS:
        group = working[working["sector"] == sector].copy()
        if group.empty:
            rows.append(
                {
                    "sector": sector,
                    "article_count": 0,
                    "event_count": 0,
                    "publisher_count": 0,
                    "optimism": 0.0,
                    "fear": 0.0,
                    "uncertainty": 0.0,
                    "attention": attention_scores.get(sector, 0.0),
                    "disagreement": 0.0,
                    "risk_intensity": 0.0,
                }
            )
            continue

        group_weights = safe_weights(group)
        risk_events = event_representatives(group)
        risk_event_weights = safe_weights(risk_events)
        weighted_risk = weighted_mean(risk_events["risk_intensity"], risk_event_weights)
        if len(risk_events) < 3:
            risk_p90 = weighted_risk
        else:
            risk_p90 = weighted_quantile(risk_events["risk_intensity"], risk_event_weights, 0.9)

        disagreement = disagreement_score(group["sentiment_score"], group_weights, resolved)
        risk_weights = resolved["risk_intensity"]
        rows.append(
            {
                "sector": sector,
                "article_count": int(len(group)),
                "event_count": int(len(risk_events)),
                "publisher_count": distinct_publisher_count(group),
                "optimism": weighted_mean(group["optimism"], group_weights),
                "fear": weighted_mean(group["fear"], group_weights),
                "uncertainty": weighted_mean(group["uncertainty"], group_weights),
                "attention": attention_scores.get(sector, 0.0),
                "disagreement": float(np.clip(disagreement, 0, 100)),
                "risk_intensity": (
                    risk_weights["weighted_mean"] * weighted_risk
                    + risk_weights["p90"] * risk_p90
                ),
            }
        )

    return pd.DataFrame(rows)


def market_coverage(
    df: pd.DataFrame, as_of: pd.Timestamp, history: pd.DataFrame, data_source: str | None
) -> dict[str, int | float | None]:
    """Compare the observed 24h event count to prior, compatible snapshots."""
    from_time = as_of - pd.Timedelta(hours=24)
    recent = df[df["published_at"].between(from_time, as_of, inclusive="right")] if not df.empty else df
    count = int(event_keys(recent).nunique())
    required = {"snapshot_date", "data_source", "pipeline_revision", "event_count_24h"}
    counts = pd.Series(dtype=float)
    if required.issubset(history.columns):
        dates = pd.to_datetime(history["snapshot_date"], errors="coerce").dt.date
        valid = (
            history["data_source"].eq(data_source)
            & history["pipeline_revision"].eq(PIPELINE_REVISION)
            & (dates < as_of.date())
        )
        prior = history[valid].copy()
        prior["snapshot_date"] = dates[valid]
        if "snapshot_timestamp" in prior:
            prior = prior.sort_values("snapshot_timestamp")
        # Raw event counts are shared by both formula versions.
        prior = prior.drop_duplicates("snapshot_date", keep="last")
        counts = pd.to_numeric(prior["event_count_24h"], errors="coerce").dropna()
    attention = None
    if count and len(counts) >= ATTENTION_MIN_HISTORY_DAYS:
        attention = 100 * float((counts.lt(count).sum() + 0.5 * counts.eq(count).sum()) / len(counts))
    return {
        "event_count_24h": count,
        "publisher_count_24h": distinct_publisher_count(recent),
        "history_days": len(counts),
        "attention": attention,
    }


def market_from_sectors(
    sectors: pd.DataFrame, attention: float | None
) -> dict[str, float | None]:
    """Absent coverage is not a zero reading. Sector attention ranks cannot be averaged."""
    covered = sectors[sectors["article_count"].gt(0)]
    scores = {
        column: float(covered[column].mean()) if not covered.empty else None
        for column in METRIC_COLUMNS
    }
    scores["attention"] = attention
    return scores


def market_metrics(
    df: pd.DataFrame,
    weights: WeightGroup | None = None,
    data_source: str | None = None,
    attention_history: pd.DataFrame | None = None,
) -> dict[str, float | None]:
    """Convenience wrapper for callers without precomputed sector scores."""
    sectors = sector_metrics(
        df,
        weights=resolve_weights(weights),
        data_source=data_source,
        attention_history=attention_history,
    )
    from src.daily_snapshots import load_market_snapshots

    as_of = pd.Timestamp(df.attrs.get("as_of", pd.Timestamp.now(tz="UTC")))
    coverage = market_coverage(df, as_of, load_market_snapshots(data_source), data_source)
    return market_from_sectors(sectors, coverage["attention"])


def top_articles(
    df: pd.DataFrame,
    sort_column: str,
    limit: int = 5,
    ascending: bool = False,
) -> pd.DataFrame:
    if df.empty or sort_column not in df.columns:
        return df.head(0)
    return df.sort_values(sort_column, ascending=ascending).head(limit)
