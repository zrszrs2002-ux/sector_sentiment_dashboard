"""Offline page checks: do not touch the collector, real caches or paid services."""

import unittest
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from src.config import PROJECT_ROOT
from src.data_loader import DEMO_DATA_LABEL, REAL_DATA_LABEL
from src.daily_snapshots import articles_to_dataframe


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.frame = articles_to_dataframe([{
            "article_id": "old", "event_id": "old", "source": "wire", "publisher": "wire",
            "title": "Archive item", "published_at": "2020-01-01T12:00:00Z",
            "collected_at": "2020-01-01T13:00:00Z", "risk_category": float("nan"),
            "sector": "Energy", "topic": "energy", "p_positive": 0.8, "p_negative": 0.1,
            "relevance_weight": 1, "dedup_factor": 1, "source_weight": 1, "agg_weight": 1,
        }])
        self.enterContext(patch("src.ui_helpers.load_dashboard_history", return_value=self.frame))
        self.enterContext(patch("src.brief_generator.read_latest_brief",
                                return_value={"content": "", "metadata": {}}))
        self.enterContext(patch("src.brief_builder.load_market_snapshots", return_value=pd.DataFrame()))

    def page(self, name, mode):
        app = AppTest.from_file(str(PROJECT_ROOT / "pages" / name), default_timeout=20)
        app.session_state["data_source_mode"] = mode
        app.run()
        self.assertFalse(app.exception)
        self.assertFalse(app.error)
        return app

    def test_archive_uses_same_clock_for_scores_and_drivers(self):
        app = self.page("1_Market_Overview.py", REAL_DATA_LABEL)
        self.assertIn("Historical replay", app.warning[0].value)
        self.assertEqual(app.metric[0].value, "1")
        self.assertTrue(any("Archive item" in row.value for row in app.markdown))
        self.assertFalse(any(metric.delta for metric in app.metric))

    def test_demo_replays_without_live_dates_and_stops_before_empty_detail(self):
        app = self.page("1_Market_Overview.py", DEMO_DATA_LABEL)
        self.assertEqual(app.metric[0].value, "1")
        self.assertIn("Demo replay", app.info[0].value)
        with patch("src.ui_helpers.load_dashboard_history", return_value=self.frame.head(0)):
            detail = self.page("3_Sector_Detail.py", DEMO_DATA_LABEL)
            self.assertFalse(detail.selectbox)
            self.assertTrue(detail.info)

    def test_explorer_never_shows_nan_as_a_risk(self):
        app = self.page("4_Article_Explorer.py", REAL_DATA_LABEL)
        risks = next(x for x in app.multiselect if x.label == "Risk category")
        self.assertEqual(risks.options, ["No risk"])
        self.assertFalse(risks.set_value(["No risk"]).run().exception)
