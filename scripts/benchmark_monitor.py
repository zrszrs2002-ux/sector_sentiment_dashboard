"""Offline load drill: deterministic news bursts, durable idempotency and bilingual threads.

Run: python -m scripts.benchmark_monitor --count 50000
Times exclude input generation, HTTP, FinBERT and Streamlit rendering.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import pandas as pd

from src import monitor, monitor_store as db
from src.news_collector import FeedConfig


def inputs(count, end):
    configs = [FeedConfig(f"Wire {i}", f"https://wire{i}.invalid/feed", 1, count, False,
                          language="en" if i % 2 else "zh", monitor_only=True) for i in range(40)]
    results = [db.FeedResult(status=200) for _ in configs]
    for i in range(count):
        # Half the observations are syndications in another feed. Some share a URL;
        # others preserve distinct URLs but have an identical headline.
        topic, copy = divmod(i, 2)
        article = i if topic % 3 else 2 * topic
        outlet = (topic + 2 * copy) % len(configs)
        published = end - pd.Timedelta(seconds=topic % 82800 + 1800)
        code = 1000000 + topic
        title = (f"发行人{code}披露债券违约处置方案" if topic % 2 == 0 else
                 f"Issuer {code} reports earnings after a change to the revenue outlook")
        results[outlet].records.append(dict(article_id=f"story-{article}", title=title,
            source=configs[outlet].source, publisher=f"Wire {outlet}", language=configs[outlet].language,
            url=f"https://wire.invalid/news/{article}", published_at=published.isoformat(),
            collected_at=(published + pd.Timedelta(minutes=15+copy)).isoformat()))
        results[outlet].received += 1
    return configs, results


def benchmark(count):
    end = pd.Timestamp("2026-01-10T12:00Z")
    configs, results = inputs(count, end)
    timings = {}
    with TemporaryDirectory() as folder:
        path = Path(folder) / "monitor.sqlite"
        states = db.initialize(path)
        start = perf_counter()
        added = db.record_poll(path, configs, results, states, "fast", 0)
        timings["ingest_s"] = perf_counter()-start
        start = perf_counter()
        again = db.record_poll(path, configs, results, db.initialize(path), "fast", 0)
        timings["repeat_s"] = perf_counter()-start
        start = perf_counter()
        rows = db.recent(path, end)
        frame = monitor.combine(pd.DataFrame(), rows, end)
        timings["query_merge_s"] = perf_counter()-start
        start = perf_counter()
        groups = monitor.thread_reports(frame)
        events = monitor.situations(groups, end, 24)
        timings["link_prioritize_s"] = perf_counter()-start
        if (added != count or again or len(rows) != count or len(events) != (count+1)//2 or
                events.reports.sum() != len(frame) or any(len({r["title"] for r in batch}) != 1
                                                         for batch in groups.values())):
            raise RuntimeError("Loss, duplicate insertion or cross-issuer merge in synthetic load drill")
        return dict(observations=added, repeat_new=again, reports=len(frame), threads=len(events),
                    **{k: round(v, 3) for k, v in timings.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=10000)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count must be positive")
    print(json.dumps(benchmark(args.count), indent=2))
