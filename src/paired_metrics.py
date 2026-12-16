"""Descriptive paired resampling of the labeled development sample, not a holdout."""

import numpy as np
import pandas as pd


RESAMPLES = 1000


def _metrics(matrices: np.ndarray) -> dict[str, np.ndarray]:
    """Batch equivalent of classification_report, including zero for unsupported classes."""
    tp = matrices.diagonal(axis1=1, axis2=2)
    denominator = matrices.sum(axis=1) + matrices.sum(axis=2)
    f1 = np.divide(2 * tp, denominator, out=np.zeros_like(tp, dtype=float), where=denominator > 0)
    return {
        "accuracy": tp.sum(axis=1) / matrices.sum(axis=(1, 2)),
        "macro_f1": f1.mean(axis=1),
    }


def paired_comparison(
    frame: pd.DataFrame, lexicon: list[str], labels: list[str], *, seed: int = 5720,
) -> pd.DataFrame:
    """Resample joint (truth, saved, lexicon) counts within each original stratum.

    Sampling counts is equivalent to drawing rows with replacement. It preserves
    pairing and uses memory proportional to the number of classes, not the archive.
    """
    strata = ["stratum_sector", "stratum_sentiment"]
    size = len(labels)
    data = frame.reset_index(drop=True)
    codes = np.array([
        pd.Categorical(values, categories=labels).codes
        for values in (data["normalized_true_sentiment"], data["normalized_finbert_prediction"], lexicon)
    ])
    bins = np.ravel_multi_index(codes, (size, size, size))
    groups = (data.groupby(strata, sort=True, dropna=False).indices.values()
              if set(strata).issubset(data) else [np.arange(len(data))])
    if not any(len(group) > 1 for group in groups):
        return pd.DataFrame()

    rng = np.random.default_rng(seed)
    draws = np.zeros((1 + RESAMPLES, size**3), dtype=np.int64)
    for group in groups:
        counts = np.bincount(bins[group], minlength=size**3)
        draws[0] += counts
        draws[1:] += rng.multinomial(len(group), counts / len(group), size=RESAMPLES)

    joint = draws.reshape(-1, size, size, size)
    saved = joint.sum(axis=3)
    neutral = np.zeros_like(saved)
    neutral[:, :, labels.index("neutral")] = saved.sum(axis=2)
    reference = _metrics(saved)
    rows = []
    for name, matrices in [("Lexicon engine", joint.sum(axis=2)), ("All-neutral baseline", neutral)]:
        for metric, values in _metrics(matrices).items():
            delta = reference[metric] - values
            low, high = np.quantile(delta[1:], [0.025, 0.975])
            rows.append(dict(baseline=name, metric=metric, difference=delta[0], p02_5=low, p97_5=high))
    return pd.DataFrame(rows)
