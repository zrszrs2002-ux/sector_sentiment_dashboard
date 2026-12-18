"""Optional FinBERT sentiment model with lexicon fallback.

When FinBERT is the primary engine, inference is batched by sentence. If a
dependency, model, or device is unavailable, processing falls back cleanly to
the local lexicon model. `analyze_article_sentiment()` at the end of this
module still performs article-level aggregation.
"""

from __future__ import annotations

import json
import math
import re
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from src.config import (
    DICTIONARY_DIR,
    FINBERT_MAX_LENGTH,
    FINBERT_MODEL_NAME,
    FINBERT_REVISION,
    PROJECT_ROOT,
    SENTIMENT_DEVICE,
    SENTIMENT_ENGINE,
    get_finbert_batch_size,
    get_finbert_loading_mode,
    get_hf_token,
)
from src.topic_risk_tagger import split_sentences


EXPECTED_FINBERT_LABELS = {"positive", "negative", "neutral"}


@dataclass
class SentenceSentiment:
    sentence: str
    p_positive: float
    p_neutral: float
    p_negative: float
    sentiment_score: float
    model_confidence: float
    engine: str = "unknown"


@dataclass
class ArticleSentiment:
    p_positive: float
    p_neutral: float
    p_negative: float
    sentiment_score: float
    model_confidence: float
    evidence_sentence: str
    sentence_results: list[SentenceSentiment]

    @property
    def engine(self) -> str:
        engines = {s.engine for s in self.sentence_results}
        if not engines:
            return "unknown"
        return next(iter(engines)) if len(engines) == 1 else "mixed"


@dataclass
class FinbertResources:
    tokenizer: Any | None
    model: Any | None
    torch_module: Any | None
    device: str
    label_to_index: dict[str, int]
    status_message: str

    @property
    def available(self) -> bool:
        return self.tokenizer is not None and self.model is not None and self.torch_module is not None


_FALLBACK_NOTICE_SHOWN = False
FINBERT_DOWNLOAD_MESSAGE = "Downloading the FinBERT model on first startup (about 440MB), please wait…"


@lru_cache(maxsize=1)
def load_sentiment_lexicon() -> dict[str, list[str]]:
    path = DICTIONARY_DIR / "sentiment_lexicon.json"
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except (OSError, json.JSONDecodeError):
        return {"positive": [], "negative": [], "uncertainty": []}


def normalize_finbert_label(label: str) -> str:
    lowered = str(label or "").lower()
    if "pos" in lowered:
        return "positive"
    if "neg" in lowered:
        return "negative"
    if "neu" in lowered:
        return "neutral"
    return lowered


def build_label_to_index(id2label: dict[Any, Any]) -> dict[str, int]:
    """Resolve FinBERT label order dynamically to prevent silent negative/neutral swaps."""
    label_to_index: dict[str, int] = {}
    for index, label in id2label.items():
        normalized_label = normalize_finbert_label(str(label))
        if normalized_label in EXPECTED_FINBERT_LABELS:
            label_to_index[normalized_label] = int(index)

    if len(id2label) != 3 or set(label_to_index.values()) != {0, 1, 2}:
        raise ValueError("FinBERT requires exactly three distinct logits indexed 0, 1, 2.")
    missing_labels = EXPECTED_FINBERT_LABELS - set(label_to_index)
    if missing_labels:
        raise ValueError(f"FinBERT label mapping is missing: {sorted(missing_labels)}; id2label={id2label}")
    if len(set(label_to_index.values())) != len(EXPECTED_FINBERT_LABELS):
        raise ValueError(f"FinBERT label mapping has duplicate indices: {label_to_index}")
    return label_to_index


def validate_label_mapping(label_to_index: dict[str, int], id2label: dict[Any, Any]) -> None:
    """Test label mapping at startup; ProsusAI/finbert commonly uses 0 positive, 1 negative, 2 neutral."""
    test_probabilities = [0.0] * (max(label_to_index.values()) + 1)
    test_probabilities[label_to_index["positive"]] = 0.7
    test_probabilities[label_to_index["negative"]] = 0.2
    test_probabilities[label_to_index["neutral"]] = 0.1
    p_positive, p_neutral, p_negative = probabilities_from_finbert(label_to_index, test_probabilities)
    if (p_positive, p_neutral, p_negative) != (0.7, 0.1, 0.2):
        raise ValueError(f"FinBERT label mapping self-test failed: id2label={id2label}; map={label_to_index}")


def resolve_device(torch_module: Any) -> str:
    configured_device = SENTIMENT_DEVICE.lower().strip()
    if configured_device == "auto":
        return "cuda" if torch_module.cuda.is_available() else "cpu"
    if configured_device == "cuda":
        if not torch_module.cuda.is_available():
            raise RuntimeError("SENTIMENT_DEVICE=cuda is configured, but torch.cuda.is_available() is currently False")
        return "cuda"
    if configured_device == "cpu":
        return "cpu"
    raise ValueError("SENTIMENT_DEVICE must be one of auto/cuda/cpu")


def pretrained_kwargs(local_files_only: bool) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "revision": FINBERT_REVISION,
        "local_files_only": local_files_only,
    }
    token = get_hf_token()
    if token:
        kwargs["token"] = token
    return kwargs


def load_pretrained_pair(auto_tokenizer: Any, auto_model: Any, local_files_only: bool) -> tuple[Any, Any]:
    local = PROJECT_ROOT / ".venv" / "finbert" / FINBERT_REVISION
    if (local / "pytorch_model.bin").is_file() or (local / "model.safetensors").is_file():
        return (auto_tokenizer.from_pretrained(local, local_files_only=True),
                auto_model.from_pretrained(local, local_files_only=True))
    kwargs = pretrained_kwargs(local_files_only)
    tokenizer = auto_tokenizer.from_pretrained(FINBERT_MODEL_NAME, **kwargs)
    model = auto_model.from_pretrained(FINBERT_MODEL_NAME, **kwargs)
    return tokenizer, model


def is_cache_miss_error(exc: Exception) -> bool:
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, OSError) or current.__class__.__name__ == "LocalEntryNotFoundError":
            return True
        current = current.__cause__ or current.__context__
    return False


def finbert_download_context() -> Any:
    print(FINBERT_DOWNLOAD_MESSAGE)
    try:
        import streamlit as st
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        if get_script_run_ctx(suppress_warning=True) is not None:
            return st.spinner(FINBERT_DOWNLOAD_MESSAGE)
    except Exception:  # noqa: BLE001 - spinner is optional outside Streamlit runtime
        pass
    return nullcontext()


def load_cached_or_download(auto_tokenizer: Any, auto_model: Any) -> tuple[Any, Any]:
    try:
        return load_pretrained_pair(auto_tokenizer, auto_model, local_files_only=True)
    except Exception as cache_exc:  # noqa: BLE001 - only cache-miss errors enter the network retry
        if not is_cache_miss_error(cache_exc):
            raise
        if get_finbert_loading_mode() == "offline":
            raise RuntimeError("FinBERT cache miss, and FINBERT_LOCAL_FILES_ONLY=1 has strict offline mode enabled.") from cache_exc
        with finbert_download_context():
            return load_pretrained_pair(auto_tokenizer, auto_model, local_files_only=False)


@lru_cache(maxsize=1)
def load_finbert_resources() -> FinbertResources:
    if SENTIMENT_ENGINE.lower() not in {"finbert", "auto"}:
        return FinbertResources(
            tokenizer=None,
            model=None,
            torch_module=None,
            device="lexicon",
            label_to_index={},
            status_message="Current sentiment engine: lexicon fallback. FinBERT is not enabled in config.",
        )

    try:
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
    except ImportError as exc:
        return FinbertResources(
            tokenizer=None,
            model=None,
            torch_module=None,
            device="lexicon",
            label_to_index={},
            status_message=f"Current sentiment engine: lexicon fallback. FinBERT dependency unavailable ({exc}).",
        )

    try:
        device = resolve_device(torch)
        tokenizer, model = load_cached_or_download(AutoTokenizer, AutoModelForSequenceClassification)
        label_to_index = build_label_to_index(model.config.id2label)
        validate_label_mapping(label_to_index, model.config.id2label)
        model.to(torch.device(device))
        model.eval()
    except Exception as exc:  # noqa: BLE001 - model unavailability must fall back cleanly
        return FinbertResources(
            tokenizer=None,
            model=None,
            torch_module=None,
            device="lexicon",
            label_to_index={},
            status_message=f"Current sentiment engine: lexicon fallback. FinBERT unavailable ({exc}).",
        )

    return FinbertResources(
        tokenizer=tokenizer,
        model=model,
        torch_module=torch,
        device=device,
        label_to_index=label_to_index,
        status_message=f"Current sentiment engine: FinBERT ({device})",
    )


def sentiment_backend_status() -> str:
    if not load_finbert_resources.cache_info().currsize:
        return "Browsing stored scores · sentiment model loads only when processing new articles."
    return load_finbert_resources().status_message


def count_terms(text: str, terms: list[str]) -> int:
    lowered = text.lower()
    total = 0
    for term in terms:
        pattern = re.escape(term.lower())
        total += len(re.findall(pattern, lowered))
    return total


def softmax(values: list[float]) -> list[float]:
    max_value = max(values)
    exp_values = [math.exp(value - max_value) for value in values]
    total = sum(exp_values)
    return [value / total for value in exp_values]


def notice_finbert_fallback_once(message: str) -> None:
    global _FALLBACK_NOTICE_SHOWN
    if _FALLBACK_NOTICE_SHOWN:
        return
    _FALLBACK_NOTICE_SHOWN = True
    print(f"Notice: {message}")


def probabilities_from_finbert(label_to_index: dict[str, int], probabilities: list[float]) -> tuple[float, float, float]:
    p_positive = float(probabilities[label_to_index["positive"]])
    p_neutral = float(probabilities[label_to_index["neutral"]])
    p_negative = float(probabilities[label_to_index["negative"]])
    return p_positive, p_neutral, p_negative


def sentence_sentiment_from_probabilities(sentence: str, probabilities: list[float], label_to_index: dict[str, int]) -> SentenceSentiment:
    p_positive, p_neutral, p_negative = probabilities_from_finbert(label_to_index, probabilities)
    sentiment_score = p_positive - p_negative
    confidence = max(p_positive, p_neutral, p_negative)
    return SentenceSentiment(
        engine="finbert",
        sentence=sentence,
        p_positive=p_positive,
        p_neutral=p_neutral,
        p_negative=p_negative,
        sentiment_score=sentiment_score,
        model_confidence=confidence,
    )


def _predict_batch(resources: FinbertResources, sentences: list[str]) -> list[SentenceSentiment]:
    inputs = resources.tokenizer(
        sentences, return_tensors="pt", padding=True, truncation=True, max_length=FINBERT_MAX_LENGTH,
    )
    inputs = {key: value.to(resources.device) for key, value in inputs.items()}
    with resources.torch_module.inference_mode():
        logits = resources.model(**inputs).logits
        probabilities = resources.torch_module.softmax(logits, dim=1).cpu().tolist()
    if any(len(row) != 3 or not all(math.isfinite(p) for p in row) for row in probabilities):
        raise ValueError("Invalid FinBERT output")
    return [
        sentence_sentiment_from_probabilities(sentence, row, resources.label_to_index)
        for sentence, row in zip(sentences, probabilities, strict=True)
    ]


def _recover_batch(resources: FinbertResources, batch: list[str]) -> list[SentenceSentiment]:
    try:
        return _predict_batch(resources, batch)
    except Exception as exc:
        # Retry smaller batches only on memory pressure, after leaving the
        # exception scope so the old tensors can be released.
        if len(batch) == 1 or not (isinstance(exc, MemoryError) or "out of memory" in str(exc).lower()):
            notice_finbert_fallback_once(f"FinBERT batch failed ({type(exc).__name__}); using lexicon for this batch.")
            return score_sentences_lexicon(batch)
    mid = len(batch) // 2
    return _recover_batch(resources, batch[:mid]) + _recover_batch(resources, batch[mid:])


_scan_predictions = ContextVar("scan_predictions", default=None)


@contextmanager
def scan_predictions(enabled=True):
    """Reuse exact, unrounded FinBERT results only within one collection + replay job."""
    token = _scan_predictions.set({} if enabled else None)
    try:
        yield
    finally:
        _scan_predictions.reset(token)


def score_sentences_finbert(sentences: list[str]) -> list[SentenceSentiment] | None:
    if not sentences:
        return []
    resources = load_finbert_resources()
    if not resources.available:
        notice_finbert_fallback_once(resources.status_message)
        return None

    # Exact reuse only; case, punctuation and input order are restored verbatim.
    cache = _scan_predictions.get()
    results = {s: cache[s] for s in sentences if s in cache} if cache else {}
    unique = sorted((s for s in dict.fromkeys(sentences) if s not in results), key=len)
    size = get_finbert_batch_size()
    for start in range(0, len(unique), size):
        batch = unique[start:start + size]
        results.update(zip(batch, _recover_batch(resources, batch), strict=True))
    if cache is not None:
        for text in unique:
            if len(cache) >= 50000:
                break
            if results[text].engine == "finbert":
                cache[text] = results[text]
    return [results[sentence] for sentence in sentences]


def score_sentence_lexicon(sentence: str) -> SentenceSentiment:
    lexicon = load_sentiment_lexicon()
    positive_hits = count_terms(sentence, lexicon.get("positive", []))
    negative_hits = count_terms(sentence, lexicon.get("negative", []))
    uncertainty_hits = count_terms(sentence, lexicon.get("uncertainty", []))

    raw_positive = 0.4 + positive_hits * 1.2
    raw_negative = 0.4 + negative_hits * 1.2
    raw_neutral = 0.8 + uncertainty_hits * 0.5
    p_positive, p_neutral, p_negative = softmax([raw_positive, raw_neutral, raw_negative])
    sentiment_score = p_positive - p_negative
    confidence = max(p_positive, p_neutral, p_negative)

    return SentenceSentiment(
        engine="lexicon",
        sentence=sentence,
        p_positive=p_positive,
        p_neutral=p_neutral,
        p_negative=p_negative,
        sentiment_score=sentiment_score,
        model_confidence=confidence,
    )


def score_sentences_lexicon(sentences: list[str]) -> list[SentenceSentiment]:
    return [score_sentence_lexicon(sentence) for sentence in sentences]


def score_sentences(sentences: list[str]) -> list[SentenceSentiment]:
    finbert_results = score_sentences_finbert(sentences)
    if finbert_results is not None:
        return finbert_results
    return score_sentences_lexicon(sentences)


def score_sentence(sentence: str) -> SentenceSentiment:
    return score_sentences([sentence])[0]


def weighted_average(values: list[float], weights: list[float]) -> float:
    total_weight = sum(weights)
    if total_weight <= 0:
        return sum(values) / len(values)
    return sum(value * weight for value, weight in zip(values, weights, strict=True)) / total_weight


def article_sentences(title: str, summary: str, content: str) -> list[str]:
    # RSS content mirrors summary. Preserve meaningful punctuation (including
    # minus signs) and never join an unpunctuated headline to the first sentence.
    seen: set[str] = set()
    sentences = []
    for field in (title, summary, content):
        for sentence in split_sentences(field):
            key = sentence.casefold().rstrip(".!?。！？").strip()
            if key and key not in seen:
                seen.add(key)
                sentences.append(sentence)
    return sentences or [""]


def aggregate_article_sentiment(title: str, sentence_results: list[SentenceSentiment]) -> ArticleSentiment:
    weights = [max(result.model_confidence, 0.1) for result in sentence_results]

    p_positive = weighted_average([result.p_positive for result in sentence_results], weights)
    p_neutral = weighted_average([result.p_neutral for result in sentence_results], weights)
    p_negative = weighted_average([result.p_negative for result in sentence_results], weights)
    total = p_positive + p_neutral + p_negative
    p_positive, p_neutral, p_negative = p_positive / total, p_neutral / total, p_negative / total

    sentiment_score = p_positive - p_negative
    confidence = max(p_positive, p_neutral, p_negative)

    evidence_candidates = [
        result
        for result in sentence_results
        if result.model_confidence >= 0.6
    ]
    if evidence_candidates:
        evidence = max(evidence_candidates, key=lambda item: abs(item.sentiment_score)).sentence
    else:
        evidence = str(title or "")

    return ArticleSentiment(
        p_positive=p_positive,
        p_neutral=p_neutral,
        p_negative=p_negative,
        sentiment_score=sentiment_score,
        model_confidence=confidence,
        evidence_sentence=evidence,
        sentence_results=sentence_results,
    )


def aggregate_sentiment_groups(
    articles: list[tuple[str, str, str]],
    sentence_groups: list[list[str]],
    flat_results: list[SentenceSentiment],
) -> list[ArticleSentiment]:
    article_results: list[ArticleSentiment] = []
    cursor = 0
    for (title, _summary, _content), sentences in zip(articles, sentence_groups, strict=True):
        next_cursor = cursor + len(sentences)
        article_results.append(aggregate_article_sentiment(title, flat_results[cursor:next_cursor]))
        cursor = next_cursor
    return article_results


def analyze_articles_sentiment(articles: list[tuple[str, str, str]]) -> list[ArticleSentiment]:
    """Collect sentences across articles and infer in batches using the current FINBERT_BATCH_SIZE setting."""
    sentence_groups = [
        article_sentences(title, summary, content)
        for title, summary, content in articles
    ]
    flat_sentences = [sentence for sentences in sentence_groups for sentence in sentences]
    return aggregate_sentiment_groups(articles, sentence_groups, score_sentences(flat_sentences))


def analyze_articles_sentiment_lexicon(
    articles: list[tuple[str, str, str]],
) -> list[ArticleSentiment]:
    """Force the existing fallback engine while preserving article aggregation."""
    sentence_groups = [
        article_sentences(title, summary, content)
        for title, summary, content in articles
    ]
    flat_sentences = [sentence for sentences in sentence_groups for sentence in sentences]
    return aggregate_sentiment_groups(
        articles,
        sentence_groups,
        score_sentences_lexicon(flat_sentences),
    )


def analyze_article_sentiment(title: str, summary: str, content: str) -> ArticleSentiment:
    """Single-article compatibility entry point implemented through the batch interface."""
    return analyze_articles_sentiment([(title, summary, content)])[0]
