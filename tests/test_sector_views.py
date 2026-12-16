"""Window and support invariants for the comparison and evidence pages."""

import unittest
from unittest.mock import patch

import pandas as pd

from src.config import PIPELINE_REVISION
from src.daily_snapshots import articles_to_dataframe
from src.data_loader import REAL_DATA_LABEL
from src.sector_views import sector_window, sector_ranking


class SectorViewTests(unittest.TestCase):
    end = pd.Timestamp("2026-07-22T12:00:00Z")

    def records(self):
        return articles_to_dataframe([
            dict(sector="Energy", article_id=str(i), event_id=str(i // 2),
                 published_at=self.end - pd.Timedelta(hours=age),
                 collected_at=self.end - pd.Timedelta(hours=age),
                 p_positive=0.6, p_neutral=0.3, p_negative=0.1, agg_weight=1,
                 dedup_factor=1, relevance_weight=1, source_weight=1)
            for i, age in enumerate([0, 2, 24, 30, 168, 169])
        ])

    def test_window_uses_exact_bounds_and_switches_attention_only_on_eligible_history(self):
        history = pd.DataFrame([
            dict(snapshot_date=(self.end - pd.Timedelta(days=i)).date(), sector="Energy",
                 attention_volume=10, data_source=REAL_DATA_LABEL, pipeline_revision=PIPELINE_REVISION)
            for i in range(31)
        ])
        data = self.records()
        with patch("src.sector_views.load_sector_snapshots", return_value=history):
            _, daily = sector_window(data, self.end, 1, REAL_DATA_LABEL)
            _, weekly = sector_window(data, self.end, 7, REAL_DATA_LABEL)
            _, prior = sector_window(data, self.end - pd.Timedelta(days=1), 7, REAL_DATA_LABEL)
        self.assertEqual(daily.article_count.tolist(), [2])
        self.assertEqual(weekly.article_count.tolist(), [4])
        self.assertEqual(weekly.event_count.tolist(), [2])
        self.assertEqual(daily.attention_basis.tolist(), ["24h rank"])
        self.assertEqual(weekly.attention_basis.tolist(), ["Historical"])
        self.assertEqual(prior.attention_basis.tolist(), ["7d rank"])
        rank = sector_ranking(weekly, prior, "attention", 1)
        self.assertTrue(rank.change.isna().all())

    def test_minimum_events_applies_to_both_windows_and_missing_is_not_zero(self):
        data = self.records()
        _, current = sector_window(data, self.end, 7, REAL_DATA_LABEL)
        _, previous = sector_window(data, self.end, 1, REAL_DATA_LABEL)
        rank = sector_ranking(current, previous, "optimism", 2)
        self.assertEqual(rank.sector.tolist(), ["Energy"])
        self.assertTrue(rank.change.isna().all())
        self.assertEqual(rank.prior_events.tolist(), [1])
        self.assertTrue(sector_ranking(current, previous, "fear", 3).empty)
        empty = previous.head(0)
        rank = sector_ranking(current, empty, "fear", 1)
        self.assertTrue(rank.previous.isna().all())
        rank = sector_ranking(current, previous.assign(optimism=0), "optimism", 1)
        self.assertAlmostEqual(rank.change.iloc[0], current.optimism.iloc[0])

    def test_matrix_keeps_missing_scores_distinct_from_zero_and_escapes_labels(self):
        from src.ui_helpers import heatmap_table
        _, current = sector_window(self.records(), self.end, 7, REAL_DATA_LABEL)
        table = heatmap_table(current.assign(sector="<Example>", fear=None, optimism=0), "relative")
        self.assertIn("&lt;Example&gt;", table)
        self.assertNotIn("<Example>", table)
        self.assertIn("<td>—</td>", table)
        self.assertIn(">0.0</td>", table)
        self.assertEqual(table.count("<td"), 6)
