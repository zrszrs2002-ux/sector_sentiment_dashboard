from __future__ import annotations

from pathlib import Path

import pandas as pd
from pandas.errors import EmptyDataError, ParserError

from src.aggregation import attention_volume_by_sector, market_coverage, market_from_sectors, sector_metrics
from src.config import (
    ACTIVE_FORMULA_VERSION,
    BASELINE_WEIGHTS,
    ENHANCED_WEIGHTS,
    EXPECTED_ARTICLE_COLUMNS,
    FORMULA_COMPONENT_COLUMNS,
    FORMULA_VERSION_BASELINE,
    FORMULA_VERSION_ENHANCED,
    MARKET_DAILY_SCORES_PATH,
    METRIC_COLUMNS,
    PIPELINE_REVISION,
    SECTOR_DAILY_SCORES_PATH,
    WORKING_SET_DAYS,
)
from src.data_loader import DEMO_DATA_LABEL, analysis_window, replay_time
from src.preprocessing import write_csv_atomic


SECTOR_SNAPSHOT_FIELDS = [
    "snapshot_date",
    "snapshot_timestamp",
    "data_source",
    "formula_version",
    "pipeline_revision",
    "window_start",
    "window_end",
    "sector",
    "article_count",
    "event_count",
    "publisher_count",
    "attention_volume",
    *METRIC_COLUMNS,
]
MARKET_SNAPSHOT_FIELDS = [
    "snapshot_date",
    "snapshot_timestamp",
    "data_source",
    "formula_version",
    "pipeline_revision",
    "window_start",
    "window_end",
    "event_count_24h",
    "publisher_count_24h",
    "article_count",
    *METRIC_COLUMNS,
]


def _read_csv(path: Path, *, strict: bool = False) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except (OSError, EmptyDataError, ParserError, UnicodeDecodeError) as exc:
        if strict:
            raise ValueError(f"Could not read {path.name}; refusing to replace it.") from exc
        return pd.DataFrame()


def _snapshot_history(path: Path, *, sector: bool) -> pd.DataFrame:
    rows = _read_csv(path, strict=True)
    required = {"snapshot_date", "data_source"}
    if sector:
        required.add("sector")
    if len(rows.columns) and not required.issubset(rows.columns):
        raise ValueError(f"Invalid snapshot header in {path.name}; refusing to replace it.")
    if not rows.empty and rows[list(required)].isna().any().any():
        raise ValueError(f"Incomplete snapshot keys in {path.name}; refusing to replace it.")
    return rows


def _mark_legacy_baseline(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    marked = df.copy()
    if "formula_version" not in marked:
        marked["formula_version"] = FORMULA_VERSION_BASELINE
    else:
        versions = marked["formula_version"].fillna("").astype(str).str.strip()
        marked["formula_version"] = versions.where(versions.ne(""), FORMULA_VERSION_BASELINE)
    if "pipeline_revision" not in marked:
        marked["pipeline_revision"] = "r1"
    else:
        revisions = marked["pipeline_revision"].fillna("").astype(str).str.strip()
        marked["pipeline_revision"] = revisions.where(revisions.ne(""), "r1")
    if "sector" in marked.columns and "article_count" in marked.columns:
        article_count = pd.to_numeric(marked["article_count"], errors="coerce").fillna(0)
        if "attention_volume" not in marked.columns:
            marked["attention_volume"] = article_count
        else:
            marked["attention_volume"] = pd.to_numeric(
                marked["attention_volume"], errors="coerce"
            ).fillna(article_count)
    return marked


def articles_to_dataframe(records: list[dict[str, str]]) -> pd.DataFrame:
    df = pd.DataFrame(records)
    if df.empty:
        return pd.DataFrame(columns=EXPECTED_ARTICLE_COLUMNS)

    for column in EXPECTED_ARTICLE_COLUMNS:
        if column not in df.columns:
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
    return df


def _upsert_rows(
    path: Path, fieldnames: list[str], rows: list[dict[str, object]], key_fields: list[str],
    *, history: pd.DataFrame | None = None,
) -> None:
    existing = _mark_legacy_baseline(_read_csv(path, strict=True) if history is None else history)
    if not existing.empty and not set(key_fields).issubset(existing.columns):
        raise ValueError(f"Invalid snapshot header in {path.name}; refusing to replace it.")
    if existing.empty:
        write_csv_atomic(path, fieldnames, rows)
        return

    for column in fieldnames:
        if column not in existing.columns:
            existing[column] = ""
    existing = existing.reindex(columns=fieldnames)

    incoming_keys = {tuple(str(row.get(key, "")) for key in key_fields) for row in rows}
    keep_mask = existing.apply(
        lambda row: tuple(str(row.get(key, "")) for key in key_fields) not in incoming_keys,
        axis=1,
    )
    merged = pd.concat([existing[keep_mask], pd.DataFrame(rows)], ignore_index=True)
    merged = merged.sort_values(key_fields).reset_index(drop=True)
    write_csv_atomic(path, fieldnames, merged.to_dict("records"))


def write_daily_snapshots(records: list[dict[str, str]], data_source: str) -> dict[str, int | str]:
    """Upsert baseline and enhanced rows for today's UTC snapshot."""
    now = pd.Timestamp.now(tz="UTC")
    history = articles_to_dataframe(records)
    end = replay_time(history) if data_source == DEMO_DATA_LABEL else now
    duration = pd.Timedelta(days=WORKING_SET_DAYS)
    df = analysis_window(history, end, duration)
    snapshot_time = now.isoformat(timespec="seconds")
    snapshot_date = end.date().isoformat() if pd.notna(end) else ""
    if df.empty or not df["published_at"].gt(end - pd.Timedelta(hours=24)).any():
        return {"snapshot_date": snapshot_date, "sector_rows": 0, "market_rows": 0}
    window = {"window_start": (end - duration).isoformat(), "window_end": end.isoformat()}
    attention_volume = attention_volume_by_sector(df)
    # Validate both files before replacing either one.
    attention_history = _snapshot_history(SECTOR_DAILY_SCORES_PATH, sector=True)
    market_history = _snapshot_history(MARKET_DAILY_SCORES_PATH, sector=False)
    coverage = market_coverage(df, end, market_history, data_source)
    formula_groups = [
        (FORMULA_VERSION_BASELINE, BASELINE_WEIGHTS),
        (FORMULA_VERSION_ENHANCED, ENHANCED_WEIGHTS),
    ]

    sector_rows: list[dict[str, object]] = []
    market_rows: list[dict[str, object]] = []
    for formula_version, weights in formula_groups:
        sector_df = sector_metrics(
            df,
            weights=weights,
            data_source=data_source,
            attention_history=attention_history,
        )
        for row in sector_df.to_dict("records"):
            sector = str(row.get("sector", ""))
            sector_rows.append(
                {
                    "snapshot_date": snapshot_date,
                    "snapshot_timestamp": snapshot_time,
                    "data_source": data_source,
                    "formula_version": formula_version,
                    "pipeline_revision": PIPELINE_REVISION,
                    **window,
                    "sector": sector,
                    "article_count": int(row.get("article_count", 0) or 0),
                    "event_count": int(row.get("event_count", 0) or 0),
                    "publisher_count": int(row.get("publisher_count", 0) or 0),
                    "attention_volume": round(float(attention_volume.get(sector, 0.0)), 6),
                    **{metric: round(float(row.get(metric, 0) or 0), 6) for metric in METRIC_COLUMNS},
                }
            )

        scores = market_from_sectors(sector_df, coverage["attention"])
        market_rows.append(
            {
                "snapshot_date": snapshot_date,
                "snapshot_timestamp": snapshot_time,
                "data_source": data_source,
                "formula_version": formula_version,
                "pipeline_revision": PIPELINE_REVISION,
                **window,
                "event_count_24h": coverage["event_count_24h"],
                "publisher_count_24h": coverage["publisher_count_24h"],
                "article_count": int(len(df)),
                **{key: round(value, 6) if value is not None else "" for key, value in scores.items()},
            }
        )

    _upsert_rows(
        SECTOR_DAILY_SCORES_PATH,
        SECTOR_SNAPSHOT_FIELDS,
        sector_rows,
        ["snapshot_date", "data_source", "formula_version", "pipeline_revision", "sector"],
        history=attention_history,
    )
    _upsert_rows(
        MARKET_DAILY_SCORES_PATH,
        MARKET_SNAPSHOT_FIELDS,
        market_rows,
        ["snapshot_date", "data_source", "formula_version", "pipeline_revision"],
        history=market_history,
    )
    return {
        "snapshot_date": snapshot_date,
        "sector_rows": len(sector_rows),
        "market_rows": len(market_rows),
    }


def load_sector_snapshots(
    data_source: str | None = None,
    formula_version: str | None = ACTIVE_FORMULA_VERSION,
) -> pd.DataFrame:
    df = _mark_legacy_baseline(_read_csv(SECTOR_DAILY_SCORES_PATH))
    if df.empty:
        return pd.DataFrame(columns=SECTOR_SNAPSHOT_FIELDS)
    for column in SECTOR_SNAPSHOT_FIELDS:
        if column not in df.columns:
            df[column] = ""
    df = df.reindex(columns=SECTOR_SNAPSHOT_FIELDS)
    if data_source:
        df = df[df["data_source"].astype(str).eq(str(data_source))]
    if formula_version:
        df = df[df["formula_version"].astype(str).eq(str(formula_version))]
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"], errors="coerce").dt.date
    for column in ["article_count", "attention_volume", *METRIC_COLUMNS]:
        df[column] = pd.to_numeric(df[column], errors="coerce")
    return df


def load_market_snapshots(
    data_source: str | None = None,
    formula_version: str | None = ACTIVE_FORMULA_VERSION,
) -> pd.DataFrame:
    df = _mark_legacy_baseline(_read_csv(MARKET_DAILY_SCORES_PATH))
    if df.empty:
        return pd.DataFrame(columns=MARKET_SNAPSHOT_FIELDS)
    for column in MARKET_SNAPSHOT_FIELDS:
        if column not in df.columns:
            df[column] = ""
    df = df.reindex(columns=MARKET_SNAPSHOT_FIELDS)
    if data_source:
        df = df[df["data_source"].astype(str).eq(str(data_source))]
    if formula_version:
        df = df[df["formula_version"].astype(str).eq(str(formula_version))]
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"], errors="coerce").dt.date
    for column in ["article_count", "event_count_24h", "publisher_count_24h", *METRIC_COLUMNS]:
        df[column] = pd.to_numeric(df[column], errors="coerce")
    return df


def select_snapshot_rows(rows: pd.DataFrame, key_columns: list[str]) -> pd.DataFrame:
    """Select one row per key, preferring the active pipeline then the latest timestamp."""
    if rows.empty:
        return rows.copy()
    selected = rows.copy()
    pipeline_values = (
        selected["pipeline_revision"]
        if "pipeline_revision" in selected
        else pd.Series("", index=selected.index, dtype="object")
    )
    timestamp_values = (
        selected["snapshot_timestamp"]
        if "snapshot_timestamp" in selected
        else pd.Series("", index=selected.index, dtype="object")
    )
    selected["_preferred_pipeline"] = (
        pipeline_values.fillna("").astype(str).eq(PIPELINE_REVISION).astype(int)
    )
    selected["_snapshot_order"] = pd.to_datetime(
        timestamp_values, utc=True, errors="coerce", format="mixed"
    )
    selected = selected.sort_values(
        ["_preferred_pipeline", "_snapshot_order"],
        kind="stable",
        na_position="first",
    )
    if key_columns:
        selected = selected.drop_duplicates(key_columns, keep="last")
    else:
        selected = selected.tail(1)
    return selected.drop(columns=["_preferred_pipeline", "_snapshot_order"])


def sector_trend(rows: pd.DataFrame, sector: str, end: pd.Timestamp, days: int) -> pd.DataFrame:
    """Keep one eligible observation per UTC date and never bridge gaps or rule changes."""
    frame = rows[rows["sector"].eq(sector)].copy()
    if frame.empty:
        return frame
    dates = pd.to_datetime(frame["snapshot_date"], utc=True, errors="coerce").dt.normalize()
    recorded = pd.to_datetime(frame["snapshot_timestamp"], utc=True, errors="coerce", format="mixed")
    # Demo snapshots can be generated much later than their simulated window.
    # Legacy snapshots lack a window end; use their actual recording time.
    if "window_end" in frame:
        cutoff = pd.to_datetime(frame["window_end"], utc=True, errors="coerce", format="mixed")
        recorded = cutoff.fillna(recorded)
    start = end.normalize() - pd.Timedelta(days=days - 1)
    eligible = dates.between(start, end) & recorded.le(end)
    frame["snapshot_date"] = dates.dt.date
    frame = select_snapshot_rows(frame[eligible], ["snapshot_date"]).sort_values("snapshot_date")
    frame = frame.loc[frame["article_count"].gt(0)].copy()
    gap = pd.to_datetime(frame["snapshot_date"]).diff().ne(pd.Timedelta(days=1))
    changed = frame["pipeline_revision"].ne(frame["pipeline_revision"].shift())
    frame["segment"] = (gap | changed).cumsum()
    return frame
