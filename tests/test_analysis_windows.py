from __future__ import annotations

import math
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from src.aggregation import market_coverage, weighted_pairwise_absolute_distance
from src.brief_builder import day_comparison
from src.config import PIPELINE_REVISION, TIME_DECAY_TAU_HOURS
from src.data_loader import REAL_DATA_LABEL, analysis_window, filter_working_set
from src.driver_analysis import collapse_articles_by_event, top_driver_articles
from src.preprocessing import preprocess_records


class AnalysisWindowTests(unittest.TestCase):
    now = pd.Timestamp("2026-07-22T14:36:29Z")

    def article(self, hours_ago, *, collected=None, name="current", value=0.8):
        when = self.now - pd.Timedelta(hours=hours_ago)
        return dict(article_id=name, title=name, sector="Energy", published_at=when,
                    collected_at=collected if collected is not None else when,
                    source="A", publisher="A", risk_intensity=25, uncertainty=10,
                    sentiment_score=value - 0.1, p_positive=value, p_negative=0.1,
                    p_neutral=0.9-value, agg_weight=0.5, dedup_factor=1.0,
                    relevance_weight=1.0, source_weight=0.5)

    def test_replay_uses_archived_clock_and_decays_at_cutoff(self):
        data = pd.DataFrame([self.article(0), self.article(72, name="old"), self.article(800)])
        view = filter_working_set(data, replay=True)
        self.assertEqual(pd.Timestamp(view.attrs["as_of"]), self.now)
        self.assertEqual(len(view), 2)
        self.assertAlmostEqual(view.iloc[1].agg_weight, 0.5 * math.exp(-72 / TIME_DECAY_TAU_HOURS))
        self.assertTrue(data.agg_weight.eq(0.5).all())

    def test_no_future_or_late_collections_or_overlap(self):
        data = pd.DataFrame([self.article(-1), self.article(24), self.article(1),
                             self.article(6, collected=self.now + pd.Timedelta(minutes=1))])
        self.assertEqual(len(analysis_window(data, self.now, pd.Timedelta(hours=24))), 1)
        drivers = top_driver_articles(data, window_hours=24, min_events=1, reference_time=self.now)
        self.assertEqual(drivers.event_article_count.tolist(), [1])

    def test_cutoffs_ignore_failures_future_records_and_preserve_mixed_precision(self):
        from src.daily_snapshots import articles_to_dataframe
        from src.data_loader import collection_cutoffs

        times = ["2026-07-21T09:00:00Z", "2026-07-21T09:08:00.900+00:00",
                 "2026-07-23T14:00:00Z", "2026-07-22T01:00:00Z"]
        data = articles_to_dataframe([dict(self.article(0), collected_at=t, published_at=t) for t in times])
        data.loc[3, "processing_error"] = "bad row"
        self.assertEqual(collection_cutoffs(data, self.now), [pd.Timestamp(times[1])])

    def test_no_false_delta_from_missing_days_or_retroactive_backfill(self):
        data = pd.DataFrame([self.article(1), self.article(95, name="old"),
                             self.article(30, collected=self.now, name="backfilled")])
        with patch("src.brief_builder.load_market_snapshots", return_value=pd.DataFrame()):
            result = day_comparison(data, REAL_DATA_LABEL, self.now, history_days=7)
        self.assertTrue(all(x is None for x in result["deltas"].values()))
        self.assertFalse(result["positions"])
        self.assertFalse(result["movers"])

    def test_adjacent_windows_share_the_same_formula_and_exclude_uncovered_sectors(self):
        data = pd.DataFrame([self.article(1), self.article(24, name="old", value=0.4)])
        result = day_comparison(data, REAL_DATA_LABEL, self.now)
        self.assertEqual(result["previous_count"], 1)
        self.assertAlmostEqual(result["deltas"]["optimism"], 28)
        self.assertEqual([m["sector"] for m in result["movers"]], ["Energy"])
        self.assertIsNone(result["scores"]["attention"])

    def test_observed_baseline_preserves_gap_and_respects_its_own_cutoff(self):
        from src.brief_builder import prior_observation

        data = pd.DataFrame([
            self.article(1), self.article(6, name="overlap"),
            self.article(96, name="older", value=0.4),
            self.article(100, name="late", collected=self.now),
        ])
        end = prior_observation(data, self.now)
        self.assertEqual(end, self.now - pd.Timedelta(hours=96))
        daily = day_comparison(data, REAL_DATA_LABEL, self.now)
        comparison = day_comparison(data, REAL_DATA_LABEL, self.now, baseline_end=end)
        self.assertEqual(daily["previous_count"], 0)
        self.assertEqual(comparison["previous_count"], 1)
        self.assertEqual(comparison["deltas"]["optimism"], 28)
        self.assertEqual(comparison["shared_sectors"], ["Energy"])
        self.assertEqual(comparison["baseline_end"], end)
        self.assertFalse(comparison["positions"])
        with self.assertRaises(ValueError):
            day_comparison(data, REAL_DATA_LABEL, self.now, baseline_end=self.now)
        with self.assertRaises(ValueError):
            day_comparison(data, REAL_DATA_LABEL, self.now, baseline_end=end, history_days=7)

    def test_no_sector_change_if_market_coverage_has_no_overlap(self):
        data = pd.DataFrame([self.article(1), dict(self.article(25), sector="Technology")])
        day = day_comparison(data, REAL_DATA_LABEL, self.now)
        self.assertFalse(day["shared_sectors"])
        self.assertIsNone(day["deltas"]["optimism"])
        self.assertFalse(day["movers"])

    def test_market_attention_needs_30_distinct_compatible_prior_days(self):
        news = pd.DataFrame([self.article(1), self.article(2), self.article(26, name="old")])
        news["event_id"] = "one"
        def history_row(i):
            return dict(snapshot_date=self.now.date() - pd.Timedelta(days=i), data_source=REAL_DATA_LABEL,
                        pipeline_revision=PIPELINE_REVISION, event_count_24h=2)
        rows = [history_row(i) for i in range(30)]
        rows += [rows[1], dict(history_row(30), pipeline_revision="r1"),
                 dict(history_row(31), data_source="Demo data")]
        cold = market_coverage(news, self.now, pd.DataFrame(rows), REAL_DATA_LABEL)
        self.assertEqual(cold["event_count_24h"], 1)
        self.assertEqual(cold["history_days"], 29)
        self.assertIsNone(cold["attention"])
        warm = market_coverage(news, self.now, pd.DataFrame(rows + [history_row(30)]), REAL_DATA_LABEL)
        self.assertEqual(warm["attention"], 0)

    def test_prefix_dedup_keeps_titles_from_duplicate_urls(self):
        rows = [dict(self.article(i, name=str(i)), url=url, title=title)
                for i, (url, title) in enumerate([
                    ("one", "First item"), ("one", "Oil price moves up slightly in Asia today"),
                    ("two", "Oil price moves up slightly in Asia today!"),
                    ("three", "Oil price moves up slightly in Asia today 2"),
                ])]
        self.assertEqual([r["dedup_factor"] for r in preprocess_records(rows)],
                         ["1.0", "0.3", "0.3", "0.7"])

    def test_fast_distance_matches_exhaustive_pairs(self):
        rng = np.random.default_rng(71)
        for n in (0, 1, 2, 12, 73):
            scores = pd.Series(rng.uniform(-1, 1, n)).round(1)
            weights = pd.Series(rng.uniform(-0.2, 1, n)).clip(lower=0)
            numerator = denominator = 0.0
            for i in range(n):
                for j in range(i):
                    numerator += weights[i] * weights[j] * abs(scores[i] - scores[j])
                    denominator += 2 * weights[i] * weights[j]
            self.assertAlmostEqual(weighted_pairwise_absolute_distance(scores, weights),
                                   numerator / denominator if denominator else 0)

    def test_collapse_preserves_representative_order_and_distinct_outlets(self):
        data = pd.DataFrame([self.article(2, name="z"), self.article(1, name="a"), self.article(4, name="b")])
        data["event_id"] = ["event", "event", "other"]
        data["publisher"] = ["A;B", None, "B"]
        data["driver_score"] = [75, 20, 4]
        result = collapse_articles_by_event(data)
        self.assertEqual(result.article_id.tolist(), ["a", "b"])
        self.assertEqual(result.source_count.tolist(), [2, 1])
        self.assertEqual(result.driver_score.tolist(), [75, 4])
        self.assertEqual(result.representative_driver_score.tolist(), [20, 4])
        self.assertEqual([r["article_id"] for r in result.iloc[0].event_articles], ["a", "z"])

    def test_blank_ids_and_missing_outlets_count_the_same_in_every_view(self):
        from src.aggregation import sector_metrics
        from src.evaluation import coverage_summary

        data = pd.DataFrame([self.article(i, name=str(i)) for i in range(5)])
        data["article_id"] = [None, "", "a", "b", "c"]
        data["event_id"] = [" ", None, "shared", " shared ", ""]
        data["publisher"] = [None, float("nan"), " A | B ", pd.NA, "  "]
        data["source"] = ["A", "A", "C", "A", "B"]
        summary = market_coverage(data, self.now, pd.DataFrame(), REAL_DATA_LABEL)
        self.assertEqual(summary["event_count_24h"], 4)
        self.assertEqual(summary["publisher_count_24h"], 2)
        self.assertEqual(coverage_summary(data)["source_count"], 2)
        grouped = collapse_articles_by_event(data)
        self.assertEqual(len(grouped), 4)
        self.assertEqual(grouped.source_count.tolist(), [1, 1, 2, 1])
        energy = sector_metrics(data).set_index("sector").loc["Energy"]
        self.assertEqual((energy.event_count, energy.publisher_count), (4, 2))
        data["sector"] = ["Unmapped", None, "", "Technology", "Energy"]
        self.assertEqual(coverage_summary(data)["sector_coverage_count"], 2)
