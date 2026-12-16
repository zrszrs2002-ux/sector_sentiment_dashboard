from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from filelock import FileLock, Timeout

from src.brief_builder import build_brief_payload
from src.config import (
    ACTIVE_FORMULA_VERSION, BRIEF_ARCHIVE_DIR, BRIEF_GENERATION_HOUR_LOCAL,
    LATEST_BRIEF_PATH, PIPELINE_REVISION,
)
from src.data_loader import DEMO_DATA_LABEL, REAL_DATA_LABEL, load_articles, replay_time
from src.llm_summary import generate_llm_brief
from src.model_replay import REPLAY_PATH, verified_view


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _parse_front_matter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    raw_meta = text[4:end]
    content = text[end + 5 :].strip()
    metadata: dict[str, str] = {}
    for line in raw_meta.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        metadata[key.strip()] = value.strip()
    return metadata, content


def _brief_path(source_mode: str) -> Path:
    if source_mode == DEMO_DATA_LABEL:
        return LATEST_BRIEF_PATH.with_name("latest_brief_demo.md")
    return LATEST_BRIEF_PATH


def _read_brief_file(path: Path, source_mode: str) -> dict:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {"metadata": {}, "content": ""}
    except (OSError, UnicodeError):
        return {"metadata": {}, "content": "", "unreadable": True}
    metadata, content = _parse_front_matter(text)
    if metadata.get("data_source") != source_mode:
        return {"metadata": {}, "content": ""}
    return {"metadata": metadata, "content": content}


def read_latest_brief(source_mode: str = REAL_DATA_LABEL) -> dict:
    return _read_brief_file(_brief_path(source_mode), source_mode)


def read_brief_as_of(source_mode: str, end: datetime) -> dict:
    """Select by actual UTC window and publication time, not the local date in a filename."""
    archive = BRIEF_ARCHIVE_DIR / "demo" if source_mode == DEMO_DATA_LABEL else BRIEF_ARCHIVE_DIR
    best = {"metadata": {}, "content": ""}
    newest = None
    for path in (_brief_path(source_mode), *archive.glob("????-??-??.md")):
        candidate = _read_brief_file(path, source_mode)
        if not candidate["content"]:
            continue
        meta = candidate["metadata"]
        try:
            cutoff = datetime.fromisoformat(meta["data_window_end"])
            generated = datetime.fromisoformat(meta["generated_at"])
        except (KeyError, ValueError):
            continue
        if not cutoff.tzinfo or not generated.tzinfo or max(cutoff, generated) > end:
            continue
        if newest is None or (cutoff, generated) > newest:
            newest = (cutoff, generated)
            best = candidate
    return best


def _latest_generated_for_date(brief_date: str, source_mode: str) -> bool:
    latest = read_latest_brief(source_mode)
    if latest.get("unreadable"):
        raise ValueError("Cannot verify the previous brief; automatic regeneration skipped.")
    metadata = latest.get("metadata", {})
    if not isinstance(metadata, dict):
        return False
    return metadata.get("brief_date") == brief_date and not metadata.get("data_snapshot_id", "").endswith("|0")


def _write_brief(content: str, metadata: dict[str, str]) -> None:
    source = metadata["data_source"]
    archive = BRIEF_ARCHIVE_DIR / "demo" if source == DEMO_DATA_LABEL else BRIEF_ARCHIVE_DIR
    archive.mkdir(parents=True, exist_ok=True)
    LATEST_BRIEF_PATH.parent.mkdir(parents=True, exist_ok=True)
    meta_text = "\n".join(f"{key}: {value}" for key, value in metadata.items())
    full_text = f"---\n{meta_text}\n---\n\n{content.strip()}\n"
    archive_path = archive / f"{metadata['brief_date']}.md"
    _atomic_write_text(archive_path, full_text)
    _atomic_write_text(_brief_path(source), full_text)


def _atomic_write_text(path: Path, text: str) -> None:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    temp_path = path.with_name(f".{path.name}.{timestamp}.tmp")
    try:
        temp_path.write_text(text, encoding="utf-8-sig")
        temp_path.replace(path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def generate_daily_brief(
    source_mode: str = REAL_DATA_LABEL, force: bool = False, *, primary_only: bool = False,
) -> dict[str, str]:
    path = _brief_path(source_mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(path) + ".lock", timeout=0):
            return _generate_daily_brief(source_mode, force, primary_only=primary_only)
    except Timeout:
        return {"status": "skipped", "message": "Brief generation already in progress."}


def _generate_daily_brief(source_mode: str, force: bool, *, primary_only: bool = False) -> dict[str, str]:
    now_local = _local_now()
    brief_date = now_local.date().isoformat()
    scheduled_time = now_local.replace(hour=BRIEF_GENERATION_HOUR_LOCAL, minute=0, second=0, microsecond=0)

    if not force and now_local < scheduled_time:
        message = f"It is not yet today's brief generation time ({BRIEF_GENERATION_HOUR_LOCAL}:00); skipping."
        print(message)
        return {"status": "skipped", "message": message}

    try:
        already_generated = not force and _latest_generated_for_date(brief_date, source_mode)
    except ValueError as exc:
        return {"status": "skipped", "message": str(exc)}
    if already_generated:
        message = "Today's brief has already been generated; skipping. Fetching and brief generation stay decoupled."
        print(message)
        return {"status": "skipped", "message": message}

    df = load_articles(source_mode=source_mode, load_all_history=True)
    if df.empty:
        message = "No data available for the brief; generation skipped."
        print(message)
        return {"status": "skipped", "message": message}

    if source_mode == REAL_DATA_LABEL and REPLAY_PATH.is_file():
        df = verified_view(df)
    end = replay_time(df) if source_mode == DEMO_DATA_LABEL else now_local.astimezone(UTC)
    payload = build_brief_payload(df, source_mode, generated_at=end)
    if not payload["coverage"]["article_count"]:
        return {"status": "skipped", "message": "No usable news in the brief window. Previous brief preserved."}
    result = generate_llm_brief(payload, primary_only=primary_only)
    metadata = {
        "brief_date": brief_date,
        "generated_at": now_local.astimezone(UTC).isoformat(timespec="seconds"),
        "generated_at_local": now_local.isoformat(timespec="seconds"),
        "data_window_start": payload["data_window"]["start"],
        "data_window_end": payload["data_window"]["end"],
        "data_snapshot_id": payload["snapshot_id"],
        "summary_source": result.get("source", "Rule template"),
        "scoring_view": df.attrs.get("scoring_view", "archive"),
        "data_source": source_mode,
        "pipeline_revision": PIPELINE_REVISION,
        "formula_version": ACTIVE_FORMULA_VERSION,
    }
    if result.get("model_id"):
        metadata["model_id"] = result["model_id"]
    if result.get("model_selection_log"):
        metadata["model_selection_log"] = result["model_selection_log"]
    if result.get("error"):
        metadata["fallback_reason"] = result["error"]

    _write_brief(result["content"], metadata)
    message = f"Daily market brief generated: {metadata['summary_source']}, date {brief_date}."
    print(message)
    return {
        "status": "generated",
        "message": message,
        "summary_source": metadata["summary_source"],
        "model_id": metadata.get("model_id", ""),
        "generated_at": metadata["generated_at"],
    }


def maybe_generate_daily_brief(source_mode: str = REAL_DATA_LABEL) -> dict[str, str]:
    return generate_daily_brief(source_mode=source_mode, force=False)
