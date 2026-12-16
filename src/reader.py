"""Private reader state and annotation queue. No changes to the news or blind batch."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd

from src.calibration import news_groups
from src.config import DATA_DIR
from src.evaluation import SENTIMENT_LABELS
from src.model_replay import input_keys

STATE_DB = DATA_DIR / "reader" / "local.sqlite"


def read_state(path: Path = STATE_DB) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    result = {}
    with closing(sqlite3.connect(path)) as db:
        for namespace, key, value in db.execute("SELECT namespace, item, value FROM reader"):
            result.setdefault(namespace, {})[key] = value
    return result


def save_item(namespace: str, key: str, value: str, path: Path = STATE_DB) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS reader (
            namespace TEXT, item TEXT, value TEXT NOT NULL, PRIMARY KEY(namespace, item))""")
        if value:
            db.execute("INSERT OR REPLACE INTO reader VALUES (?, ?, ?)", (namespace, key, value))
        else:
            db.execute("DELETE FROM reader WHERE namespace=? AND item=?", (namespace, key))


def combined_labels(frame, original, extra):
    """Join local labels only with the same text, never overwriting existing human judgments."""
    if not extra:
        return original
    joined = frame.loc[frame.article_id.isin(extra), ["article_id", "title", "summary", "content"]].copy()
    keys = input_keys(joined)
    stored = joined.article_id.map(extra)
    joined["label_sentiment"] = stored.str.partition(":")[0]
    if len(joined) != len(extra) or not (stored == joined.label_sentiment + ":" + keys).all():
        raise ValueError("Local label input changed. Check the archive before refitting.")
    if not joined.label_sentiment.isin(SENTIMENT_LABELS).all():
        raise ValueError("Invalid local label")
    return pd.concat([original, joined], ignore_index=True)


def review_queue(frame, excluded, *, uncertain=True, limit=40):
    """Choose one recent report per unseen group. Do not reveal predictions to the annotator."""
    groups = news_groups(frame)
    data = frame[~groups.isin(groups[frame.article_id.isin(excluded)])].copy()
    data["group"] = groups
    data = data[data.processing_error.fillna("").eq("") & data.title.fillna("").str.strip().ne("")]
    now = pd.Timestamp.now(tz="UTC")
    data = data[data.published_at.le(now) & data.collected_at.le(now)]
    data = data.sort_values("published_at", ascending=False).head(1000)
    if uncertain:
        data = data.sort_values("model_confidence", kind="stable")
    else:
        data = data.sample(frac=1, random_state=5720)
    chosen = data.drop_duplicates("group").head(limit).copy()
    chosen["input_key"] = input_keys(chosen)
    return chosen[["article_id", "title", "summary", "url", "published_at", "input_key"]]


def reading_queue(frame, end, *, hours=24, sectors=(), mode="综合", seen=None, saved=None):
    """Rank events after filtering. A single sector cannot crowd out every other story."""
    from src.driver_analysis import event_driver_rows

    subset = frame[frame.published_at.between(end - pd.Timedelta(hours=hours), end, inclusive="right")
                   & frame.collected_at.le(end)]
    if "processing_error" in subset:
        subset = subset[subset.processing_error.fillna("").eq("")]
    if sectors:
        subset = subset[subset.sector.isin(sectors)]
    events = event_driver_rows(subset)
    if events.empty:
        return events
    events["latest"] = events.event_articles.map(lambda members: members[0]["published_at"])
    if mode == "未读":
        events = events[~events.event_id.isin(seen or [])].copy()
    elif mode == "收藏":
        events = events[events.event_id.isin(saved or [])].copy()
    elif mode == "多源":
        events = events[events.source_count.ge(2)].copy()
    elif mode == "风险":
        events = events[events.risk_intensity.gt(0)]
        return events.sort_values(["risk_intensity", "latest"], ascending=False)
    elif mode == "最新":
        return events.sort_values("latest", ascending=False)
    if events.empty:
        return events
    age = (end - events.latest).dt.total_seconds() / 3600
    # Saturating coverage credit, continuous freshness, then a diversity pass.
    events["priority"] = (0.55 * events.driver_score.clip(upper=100)
                          + 25 * 0.5 ** (age / 12)
                          + 10 * (events.source_count - 1).clip(0, 2))
    events = events.sort_values(["priority", "latest"], ascending=False, kind="stable")
    events["round"] = events.groupby("sector", dropna=False).cumcount() // 2
    return events.sort_values("round", kind="stable")


def story_excerpt(row: dict) -> str:
    """Google RSS strings often concatenate unrelated headlines; don't imply they are prose."""
    if "Google News" in str(row.get("source", "")):
        return ""
    summary = row.get("summary")
    if not isinstance(summary, str):
        return ""
    text = " ".join(summary.split()).removeprefix("Key Takeaways").strip()
    title = str(row["title"]).strip()
    if title and text.casefold().startswith(title.casefold()):
        text = text[len(title):].lstrip(" .-:–—")
    return text[:240].rsplit(" ", 1)[0] + "…" if len(text) > 240 else text
