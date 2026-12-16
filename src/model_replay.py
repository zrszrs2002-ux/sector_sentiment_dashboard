"""Read-only FinBERT rescore of the archive. Never relabel stored engine provenance."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import numpy as np
import pandas as pd
from filelock import FileLock

from src.aggregation import apply_article_formula
from src.config import FINBERT_REVISION, LAB_DIR
from src.preprocessing import write_csv_atomic
from src.sentiment_model import analyze_articles_sentiment

REPLAY_PATH = LAB_DIR / "finbert.csv"
PROBS = ["p_negative", "p_neutral", "p_positive"]
TEXT = ["title", "summary", "content"]
RECIPE = f"{FINBERT_REVISION}:dedup-confidence-v1"


def input_keys(frame: pd.DataFrame) -> pd.Series:
    return pd.Series([
        sha256("\0".join([RECIPE, *parts]).encode()).hexdigest()
        for parts in frame[TEXT].fillna("").astype(str).itertuples(index=False, name=None)
    ], index=frame.index)


def read_scores(frame: pd.DataFrame, path: Path = REPLAY_PATH) -> pd.DataFrame:
    """Align by stable ID and exact input bytes. Missing or changed inputs require inference."""
    required = ["article_id", "input_key", *PROBS, "evidence_sentence"]
    if not path.exists():
        return pd.DataFrame(columns=required)
    saved = pd.read_csv(path, dtype=str, keep_default_na=False)
    if not set(required).issubset(saved) or saved.article_id.duplicated().any():
        raise ValueError("Invalid prediction cache. Rebuild with --rebuild.")
    saved[PROBS] = saved[PROBS].apply(pd.to_numeric, errors="coerce")
    p = saved[PROBS].to_numpy()
    valid = ((p >= 0) & (p <= 1)).all(axis=1) & np.isclose(p.sum(axis=1), 1, atol=1e-6)
    keys = input_keys(frame.set_index("article_id", verify_integrity=True))
    return saved[valid & saved.input_key.eq(saved.article_id.map(keys))][required].copy()


def rescore(frame: pd.DataFrame, path: Path = REPLAY_PATH, *, rebuild=False) -> int:
    if frame.empty or frame.article_id.duplicated().any() or frame.article_id.isna().any():
        raise ValueError("Expected nonempty archive with unique article IDs")
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=0):
        saved = pd.DataFrame() if rebuild else read_scores(frame, path)
        pending = frame if saved.empty else frame[~frame.article_id.isin(saved.article_id)]
        if pending.empty:
            return 0
        records = saved.to_dict("records")
        for offset in range(0, len(pending), 512):
            chunk = pending.iloc[offset:offset + 512]
            inputs = list(chunk[TEXT].fillna("").astype(str).itertuples(index=False, name=None))
            results = analyze_articles_sentiment(inputs)
            for article_id, key, result in zip(chunk.article_id, input_keys(chunk), results, strict=True):
                if result.engine != "finbert":
                    raise RuntimeError("Not all rows used FinBERT. Existing cache preserved.")
                vector = np.array([result.p_negative, result.p_neutral, result.p_positive])
                if not np.isfinite(vector).all() or (vector < 0).any() or not np.isclose(vector.sum(), 1):
                    raise ValueError("Invalid FinBERT result; previous cache preserved")
                records.append(dict(article_id=article_id, input_key=key, p_negative=result.p_negative,
                                    p_neutral=result.p_neutral, p_positive=result.p_positive,
                                    evidence_sentence=result.evidence_sentence))
        write_csv_atomic(path, list(records[0]), records)
        return len(pending)


def replay(frame: pd.DataFrame, scores: pd.DataFrame) -> pd.DataFrame:
    """Recompute all probability-dependent display fields together; no silent partial replay."""
    aligned = scores.set_index("article_id", verify_integrity=True).reindex(frame.article_id)
    if aligned[PROBS].isna().any().any() or frame.empty:
        raise ValueError("Replay does not cover the archive")
    out = frame.copy()
    p = aligned[PROBS].to_numpy(dtype=float)
    out[PROBS] = p
    out["model_confidence"] = p.max(axis=1)
    out["sentiment_score"] = out["disagreement_input"] = p[:, 2] - p[:, 0]
    out["entropy_norm"] = -(p * np.log(p.clip(min=1e-12))).sum(axis=1) / np.log(3)
    out["evidence_sentence"] = aligned.evidence_sentence.to_numpy()
    out["sentiment_engine"] = "finbert"
    out["sentiment_revision"] = FINBERT_REVISION
    return apply_article_formula(out)


def verified_view(frame: pd.DataFrame) -> pd.DataFrame:
    """Use a complete, current replay or explicitly fall back to the original archive."""
    try:
        scores = read_scores(frame)
        if len(scores) == len(frame) and len(frame):
            out = replay(frame, scores)
            out.attrs["scoring_view"] = "FinBERT"
            return out
    except (OSError, ValueError, KeyError):
        pass
    out = frame.copy()
    out.attrs["scoring_view"] = "archive-fallback"
    return out
