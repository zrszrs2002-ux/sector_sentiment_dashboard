from __future__ import annotations

import pandas as pd

from src.aggregation import event_keys, event_representatives
from src.config import DRIVER_MIN_EVENTS, DRIVER_WINDOW_HOURS, EVENT_COVERAGE_BOOST
from src.rss_sources import split_multi_value


def macro_articles(df: pd.DataFrame) -> pd.DataFrame:
    """Return macro/market news not mapped to the 11 sectors."""
    if df.empty or "sector" not in df:
        return df.head(0).copy()
    return df[df["sector"].fillna("").astype(str).eq("Unmapped")].copy()


def normalized_weight_score(weights: pd.Series) -> pd.Series:
    clean_weights = pd.to_numeric(weights, errors="coerce").fillna(0).clip(lower=0)
    max_weight = float(clean_weights.max()) if len(clean_weights) else 0.0
    if max_weight <= 0:
        return pd.Series(0.0, index=weights.index)
    return clean_weights / max_weight * 100


# Driver reason copy is maintained here in one place (user-facing language, no internal detail).
def driver_reason(row: pd.Series) -> str:
    if str(row.get("sector", "")) == "Unmapped":
        return "Macro/market-level news: shapes overall market sentiment and isn't tied to a single sector."
    if float(row.get("risk_intensity", 0)) >= 70:
        return "Contains a clear high-intensity risk factor that may pressure sector sentiment."
    if abs(float(row.get("sentiment_score", 0))) >= 0.25:
        return "Sentiment direction is pronounced, which may drive the optimism or fear metrics."
    return "Ranked by risk, sentiment strength, uncertainty and article weight."


def coverage_reason(source_count: int) -> str:
    return f"Covered jointly by {int(source_count)} outlets, so its importance was boosted."


def add_driver_scores(df: pd.DataFrame) -> pd.DataFrame:
    """Add a Top Drivers display score without changing six-dimensional aggregation."""
    if df.empty:
        return df.copy()

    scored = df.copy()
    def numeric(field: str) -> pd.Series:
        values = scored.get(field, pd.Series(0, index=scored.index))
        return pd.to_numeric(values, errors="coerce").fillna(0)

    points = pd.DataFrame({
        "Risk": 0.4 * numeric("risk_intensity"),
        "Sentiment": 25 * numeric("sentiment_score").abs(),
        "Uncertainty": 0.2 * numeric("uncertainty"),
        "Weight": 0.15 * normalized_weight_score(numeric("agg_weight")),
    })
    scored["driver_score"] = points.sum(axis=1)
    scored["driver_points"] = points.to_dict("records")
    scored["driver_reason"] = scored.apply(driver_reason, axis=1)
    return scored


def collapse_articles_by_event(df: pd.DataFrame) -> pd.DataFrame:
    """Return one highest-agg-weight representative per persisted event ID."""
    if df.empty:
        return df.copy()

    working = df.copy()
    working["event_id"] = event_keys(df)
    # Sort the frame twice, not thousands of tiny frames once per event.
    representatives = event_representatives(working).set_index("event_id", drop=False)
    representatives = representatives.loc[working["event_id"].unique()].copy()
    article_fields = [
        "article_id",
        "title",
        "source",
        "publisher",
        "published_at",
        "url",
        "agg_weight",
        "content_level",
        "evidence_sentence",
    ]
    if "driver_score" in working:
        article_fields.append("driver_score")
        if "driver_points" in working:
            article_fields.extend(["driver_points", "driver_reason", "risk_evidence"])
        representatives["representative_driver_score"] = representatives["driver_score"]
        working["driver_score"] = pd.to_numeric(working["driver_score"], errors="coerce").fillna(0)

    details = working.reindex(columns=["event_id", *article_fields]).sort_values(
        "published_at", ascending=False, kind="stable"
    )
    articles: dict[str, list[dict]] = {}
    publishers: dict[str, set[str]] = {}
    for article in details.to_dict("records"):
        key = article.pop("event_id")
        articles.setdefault(key, []).append(article)
        names = split_multi_value(article["publisher"]) or split_multi_value(article["source"])
        publishers.setdefault(key, set()).update(names)

    representatives["event_articles"] = [articles[key] for key in representatives.index]
    representatives["event_article_count"] = representatives["event_articles"].map(len)
    representatives["source_count"] = [len(publishers[key]) for key in representatives.index]
    if "driver_score" in working:
        # Choose the newest report on a tie. Keep the highest-weight representative
        # independent of the highest-impact report and trace each score to its inputs.
        impact = representatives["event_articles"].map(lambda items: max(items, key=lambda a: a["driver_score"]))
        representatives["impact_article"] = impact
        representatives["driver_score"] = impact.map(lambda a: a["driver_score"])
        if "driver_points" in working:
            representatives["driver_reason"] = impact.map(lambda a: a["driver_reason"])
    return representatives.reset_index(drop=True)


def event_driver_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Build event-level driver rows without mutating article aggregation fields."""
    events = collapse_articles_by_event(add_driver_scores(df))
    if events.empty:
        return events

    source_counts = pd.to_numeric(events["source_count"], errors="coerce").fillna(0)
    events["coverage_boost_applied"] = source_counts.ge(3)
    events["driver_score"] = pd.to_numeric(events["driver_score"], errors="coerce").fillna(0)
    events.loc[events["coverage_boost_applied"], "driver_score"] *= EVENT_COVERAGE_BOOST
    events["driver_score"] = events["driver_score"].clip(upper=100 * EVENT_COVERAGE_BOOST)
    boosted = events["coverage_boost_applied"]
    events.loc[boosted, "driver_reason"] = events.loc[boosted, "driver_reason"].astype(str) + " " + source_counts[
        boosted
    ].astype(int).map(coverage_reason)
    return events


def _utc_timestamp(value: object | None) -> pd.Timestamp:
    timestamp = pd.Timestamp.now(tz="UTC") if value is None else pd.Timestamp(value)
    if pd.isna(timestamp):
        raise ValueError("Invalid reference time for Top Drivers.")
    return timestamp.tz_localize("UTC") if timestamp.tzinfo is None else timestamp.tz_convert("UTC")


def _driver_window_options(initial_window_hours: int) -> tuple[int, ...]:
    initial = max(1, int(initial_window_hours))
    return tuple(dict.fromkeys(hours for hours in (initial, 72, 168) if hours >= initial))


def recent_event_driver_rows(
    df: pd.DataFrame,
    window_hours: int = DRIVER_WINDOW_HOURS,
    min_events: int = DRIVER_MIN_EVENTS,
    reference_time: object | None = None,
) -> tuple[pd.DataFrame, int]:
    """Filter by publication time before event collapsing, expanding the window when news is sparse."""
    windows = _driver_window_options(window_hours)
    used_window = windows[-1]
    if df.empty or "published_at" not in df:
        return df.head(0).copy(), used_window

    reference = _utc_timestamp(reference_time)
    published = pd.to_datetime(df["published_at"], errors="coerce", utc=True)
    required_events = max(1, int(min_events))
    last_events = df.head(0).copy()
    for candidate_window in windows:
        threshold = reference - pd.Timedelta(hours=candidate_window)
        eligible = published.between(threshold, reference, inclusive="right")
        if "collected_at" in df:
            eligible &= pd.to_datetime(df["collected_at"], errors="coerce", utc=True).le(reference)
        window_articles = df.loc[eligible].copy()
        events = event_driver_rows(window_articles)
        last_events = events
        used_window = candidate_window
        if len(events) >= required_events:
            break
    return last_events, used_window


def top_driver_articles(
    df: pd.DataFrame,
    limit: int = 5,
    macro_limit: int = 1,
    window_hours: int | None = None,
    min_events: int = DRIVER_MIN_EVENTS,
    reference_time: object | None = None,
) -> pd.DataFrame:
    """Return key driver events; when a window is supplied, collapse and rank only news inside it."""
    used_window: int | None = None
    if window_hours is None:
        events = event_driver_rows(df)
    else:
        events, used_window = recent_event_driver_rows(
            df,
            window_hours=window_hours,
            min_events=min_events,
            reference_time=reference_time,
        )
    if events.empty:
        if used_window is not None:
            events.attrs["driver_window_hours"] = used_window
        return events

    ranked_events = events.sort_values("driver_score", ascending=False, kind="stable")
    top_regular = ranked_events.head(limit)
    top_macro = macro_articles(ranked_events).head(macro_limit)
    guaranteed_macro_ids: set[str] = set()
    if top_macro.empty:
        result = top_regular
    else:
        natural_ids = set(top_regular["event_id"].astype(str))
        macro_ids = set(top_macro["event_id"].astype(str))
        guaranteed_macro_ids = macro_ids - natural_ids
        if guaranteed_macro_ids:
            non_macro = ranked_events[~ranked_events["event_id"].astype(str).isin(macro_ids)]
            regular_slots = max(0, limit - len(top_macro))
            result = pd.concat([non_macro.head(regular_slots), top_macro], ignore_index=True)
        else:
            result = top_regular
    result = result.sort_values("driver_score", ascending=False, kind="stable").head(limit).copy()
    result["macro_guaranteed"] = result["event_id"].astype(str).isin(guaranteed_macro_ids)
    if used_window is not None:
        result.attrs["driver_window_hours"] = used_window
    return result
