"""Grouped, nested out-of-fold evaluation of a small supervised FinBERT head.

The transformer is frozen. Models consume only log probabilities; labels never
enter feature construction. Scored candidates are not silently promoted.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.evaluation import SENTIMENT_LABELS, normalize_sentiment_label
from src.model_replay import PROBS
from src.preprocessing import normalize_title


@dataclass
class Experiment:
    metrics: pd.DataFrame
    predictions: pd.DataFrame
    weights: np.ndarray
    strength: float
    group_count: int
    folds: pd.DataFrame
    forward: pd.DataFrame
    balanced: bool
    temperature: float


def news_groups(frame: pd.DataFrame) -> pd.Series:
    """Union transitive links across events, duplicate URLs and normalized titles."""
    if frame.article_id.duplicated().any() or frame.article_id.isna().any():
        raise ValueError("Expected a unique article ID for every row")
    parent = {key: key for key in frame.article_id}

    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    seen = {}
    for field in ("event_id", "url", "title"):
        if field not in frame:
            continue
        for key, value in zip(frame.article_id, frame[field].fillna("").astype(str), strict=True):
            value = normalize_title(value) if field == "title" else value.strip()
            if value:
                a, b = root(key), root(seen.setdefault((field, value), key))
                parent[max(a, b)] = min(a, b)
    return frame.article_id.map(root)


def folds_for(groups: np.ndarray, count: int, seed: int) -> np.ndarray:
    ids = sorted(set(groups), key=lambda v: hashlib.sha256(f"{seed}:{v}".encode()).digest())
    if len(ids) < count:
        raise ValueError("Too few independent news groups for cross-validation")
    lookup = {value: i % count for i, value in enumerate(ids)}
    return np.array([lookup[v] for v in groups])


def features(p: np.ndarray) -> np.ndarray:
    if not (np.isfinite(p).all() and (p >= 0).all() and (p <= 1).all()
            and np.allclose(p.sum(axis=1), 1, atol=1e-5)):
        raise ValueError("Invalid probability vectors")
    x = np.log(p.clip(min=1e-6))
    return np.column_stack((x - x.mean(axis=1, keepdims=True), np.ones(len(p))))


def predict(x, weights):
    logits = x @ weights
    exp = np.exp(logits - logits.max(axis=1, keepdims=True))
    return exp / exp.sum(axis=1, keepdims=True)


IDENTITY = np.vstack((np.eye(3), np.zeros(3)))
# Zero means no additional fit. Other candidates shrink the head towards identity.
STRENGTHS = (0.0, 1.0, 0.1, 0.01)


def sample_weights(y, balanced):
    if not balanced:
        return np.ones(len(y))
    return len(y) / (3 * np.bincount(y, minlength=3)[y])


def fit_head(x, y, strength, balanced=False):
    weights = IDENTITY.copy()
    if strength == 0:
        return weights
    target = np.eye(3)[y]
    mass = sample_weights(y, balanced)[:, None]
    step = 1 / (np.linalg.norm(x * np.sqrt(mass), ord=2) ** 2 / (2 * len(y)) + strength)
    for _ in range(240):
        gradient = x.T @ ((predict(x, weights) - target) * mass) / len(y) + strength * (weights - IDENTITY)
        weights -= step * gradient
        if np.max(np.abs(gradient)) < 1e-7:
            break
    return weights


def log_loss(p, y, balanced=False):
    return np.average(-np.log(p[np.arange(len(y)), y].clip(min=1e-12)), weights=sample_weights(y, balanced))


def choose_strength(x, y, groups, balanced):
    fold = folds_for(groups, 3, 231)
    losses = []
    for strength in STRENGTHS:
        predicted = np.zeros((len(y), 3))
        for i in range(3):
            test = fold == i
            head = fit_head(x[~test], y[~test], strength, balanced)
            predicted[test] = predict(x[test], head)
        losses.append(log_loss(predicted, y, balanced))
    return STRENGTHS[int(np.argmin(losses))]


def fit_temperature(x, y):
    # Scale logits only: class order is invariant for every positive temperature.
    grid = (0.67, 0.8, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0)
    return min(grid, key=lambda t: log_loss(predict(x, IDENTITY / t), y))


def measures(p, y):
    guessed = p.argmax(axis=1)
    cm = np.bincount(y * 3 + guessed, minlength=9).reshape(3, 3)
    f1 = 2 * cm.diagonal() / np.maximum(1, cm.sum(axis=0) + cm.sum(axis=1))
    return {"Accuracy": float((guessed == y).mean()), "Macro F1": float(f1.mean()),
            "Brier": float(np.square(p - np.eye(3)[y]).sum(axis=1).mean()),
            "Log loss": float(log_loss(p, y)),
            **{f"{label} recall": cm[i, i] / max(1, cm[i].sum()) for i, label in enumerate(SENTIMENT_LABELS)}}


def run_experiment(frame: pd.DataFrame, annotations: pd.DataFrame, *, balanced=True) -> Experiment:
    if not {"article_id", "label_sentiment"}.issubset(annotations):
        raise ValueError("Missing article_id or label_sentiment")
    labels = annotations.fillna("").copy()
    if labels.article_id.duplicated().any() or labels.article_id.astype(str).str.strip().eq("").any():
        raise ValueError("Missing or duplicate annotation ID")
    labels = labels[labels.label_sentiment.astype(str).str.strip().ne("")].copy()
    labels["truth"] = labels.label_sentiment.map(normalize_sentiment_label)
    if not labels.truth.isin(SENTIMENT_LABELS).all():
        raise ValueError("Unknown sentiment label")
    if not labels.article_id.isin(frame.article_id).all():
        raise ValueError("Some labeled IDs have no verified prediction")
    data = frame.assign(group=news_groups(frame)).set_index("article_id").loc[labels.article_id].copy()
    for col in ["title", "summary", "content"]:
        if col in labels and col in data:
            if not np.array_equal(labels[col].astype(str), data[col].fillna("").astype(str)):
                raise ValueError(f"Article {col} differs from the labeled input")
    data["truth"] = labels.truth.to_numpy()
    data = data.sort_index()
    groups = data.group.to_numpy()
    y = pd.Categorical(data.truth, categories=SENTIMENT_LABELS).codes.astype(int)
    # A development guard, not a statistical guarantee of sufficient data.
    if len(set(groups)) < 30 or min(len(set(groups[y == i])) for i in range(3)) < 5:
        raise ValueError("Need 30 independent groups and at least 5 per sentiment class")
    raw = data[PROBS].to_numpy(dtype=float)
    x = features(raw)
    fold = folds_for(groups, 5, 5720)
    calibrated = np.zeros_like(raw)
    softened = np.zeros_like(raw)
    report = []
    for i in range(5):
        test = fold == i
        if len(set(y[~test])) < 3:
            raise ValueError("A training fold lacks a sentiment class")
        strength = choose_strength(x[~test], y[~test], groups[~test], balanced)
        weights = fit_head(x[~test], y[~test], strength, balanced)
        calibrated[test] = predict(x[test], weights)
        softened[test] = predict(x[test], IDENTITY / fit_temperature(x[~test], y[~test]))
        report.append({"Fold": i + 1, "Articles": int(test.sum()), "Groups": len(set(groups[test])),
                       "Penalty": strength, "Raw loss": log_loss(raw[test], y[test]),
                       "Tuned loss": log_loss(calibrated[test], y[test])})
    metrics = pd.DataFrame([{"Model": name, **measures(scores, y)}
                            for name, scores in [("FinBERT", raw), ("Tuned · OOF", calibrated), ("Temperature · OOF", softened)]])
    out = data[["group", "truth"]].copy()
    out["fold"] = fold + 1
    for name, probs in [("raw", raw), ("tuned", calibrated)]:
        out[name] = np.asarray(SENTIMENT_LABELS)[probs.argmax(axis=1)]
        out[name + "_confidence"] = probs.max(axis=1)
    out[PROBS] = calibrated
    # Refit only after collecting held-out predictions. Never report fit-set metrics.
    forward = pd.DataFrame()
    if "published_at" in data:
        times = pd.to_datetime(data.published_at, errors="coerce", utc=True, format="mixed")
        if "collected_at" in data:
            times = pd.concat([times, pd.to_datetime(data.collected_at, utc=True)], axis=1).max(axis=1)
        boundary = times.quantile(0.8)
        # Purge events that span the boundary rather than moving late reports into training.
        train = (times.groupby(groups).transform("max") < boundary).to_numpy()
        test = (times.groupby(groups).transform("min") >= boundary).to_numpy()
        if train.sum() and test.sum() and len(set(groups[train])) >= 5 and len(set(y[train])) == 3:
            lam = choose_strength(x[train], y[train], groups[train], balanced)
            head = fit_head(x[train], y[train], lam, balanced)
            forward = pd.DataFrame([
                {"Model": name, "Train": int(train.sum()), "Later": int(test.sum()),
                 **measures(probs, y[test])}
                for name, probs in [("FinBERT", raw[test]), ("Tuned", predict(x[test], head)),
                                    ("Temperature", predict(x[test], IDENTITY / fit_temperature(x[train], y[train])))]
            ])
    strength = choose_strength(x, y, groups, balanced)
    return Experiment(metrics, out, fit_head(x, y, strength, balanced), strength,
                      len(set(groups)), pd.DataFrame(report), forward, balanced, fit_temperature(x, y))


def shadow_preview(frame: pd.DataFrame, result: Experiment) -> pd.DataFrame:
    """Preview the newest unseen groups; never score training examples as new evidence."""
    groups = news_groups(frame)
    available = frame.loc[~groups.isin(result.predictions.group)].copy()
    available = available.loc[available.processing_error.fillna("").eq("")]
    available = available.sort_values("collected_at", ascending=False).head(500)
    if available.empty:
        return pd.DataFrame()
    x = features(available[PROBS].to_numpy(float))
    summaries = []
    for name, weights in [("原始 FinBERT", IDENTITY), ("分类层调优", result.weights),
                          ("温度校准", IDENTITY / result.temperature)]:
        p = predict(x, weights)
        counts = np.bincount(p.argmax(axis=1), minlength=3)
        summaries.append({"方案": name, "负向": counts[0], "中性": counts[1], "正向": counts[2],
                          "平均置信度": p.max(axis=1).mean()})
    return pd.DataFrame(summaries)
