"""One bounded local job: collect, score new inputs, refit a shadow model and record status."""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pandas as pd
from filelock import FileLock, Timeout

from src.calibration import run_experiment, shadow_preview
from src.config import ANNOTATION_BLIND_PATH, LAB_DIR, FINBERT_REVISION
from src.data_loader import load_real_articles
from src.model_replay import read_scores, replay, rescore
from src.news_collector import collect_rss_news
from src.reader import combined_labels, read_state
from src.sentiment_model import scan_predictions

STATUS = LAB_DIR / "last_scan.json"
REPORT = LAB_DIR / "candidate.json"


def save_json(path: Path, result: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def refit(frame):
    original = pd.read_csv(ANNOTATION_BLIND_PATH, dtype=str)
    labels = combined_labels(frame, original, read_state().get("labels", {}))
    experiment = run_experiment(frame, labels)
    report = {
        "created": datetime.now(timezone.utc).isoformat(), "revision": FINBERT_REVISION,
        "status": "shadow", "labeled": len(experiment.predictions), "groups": experiment.group_count,
        "weights": experiment.weights.tolist(), "penalty": experiment.strength,
        "temperature": experiment.temperature, "metrics": experiment.metrics.to_dict("records"),
        "later": experiment.forward.to_dict("records"), "folds": experiment.folds.to_dict("records"),
        "unlabeled_preview": shadow_preview(frame, experiment).to_dict("records"),
    }
    save_json(REPORT, report)
    return experiment


def scan(*, fetch=True, rebuild=False):
    LAB_DIR.mkdir(parents=True, exist_ok=True)
    with FileLock(str(LAB_DIR / "scan.lock"), timeout=0), scan_predictions(enabled=fetch and not rebuild):
        status = {"started": datetime.now(timezone.utc).isoformat(), "status": "failed"}
        try:
            if fetch:
                result = collect_rss_news(generate_brief=False)
                status.update({k: result[k] for k in ("successful_feed_count", "feed_count", "new_record_count")})
                status["failed_sources"] = sorted({row["source"] for row in result["failures"]})
                if "alerts" in result:
                    status["alert_changes"] = len(result["alerts"]) if result["alerts"] is not None else None
                if result["all_failed"]:
                    status["reason"] = "No usable RSS feeds"
                    return status
            frame = load_real_articles(load_all_history=True)
            status["status"] = "partial"
            status["inferred"] = rescore(frame, rebuild=rebuild)
            verified = replay(frame, read_scores(frame))
            status["verified"] = len(verified)
            if ANNOTATION_BLIND_PATH.exists():
                status["labeled"] = len(refit(verified).predictions)
            status["status"] = "ok"
        except Exception as exc:
            # Do not persist provider messages or private data in unattended logs.
            status["reason"] = type(exc).__name__
            raise
        finally:
            status["finished"] = datetime.now(timezone.utc).isoformat()
            if fetch:
                save_json(STATUS, status)
        return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="No feeds, downloads or generation")
    parser.add_argument("--rebuild", action="store_true", help="Recompute rather than reuse verified predictions")
    args = parser.parse_args()
    if args.offline:
        os.environ["FINBERT_LOCAL_FILES_ONLY"] = "1"
    try:
        result = scan(fetch=not args.offline, rebuild=args.rebuild)
    except Timeout:
        raise SystemExit("A scan is already running.")
    print(result)
    raise SystemExit(0 if result["status"] == "ok" else 1)
