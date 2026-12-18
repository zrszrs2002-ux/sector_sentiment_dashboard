"""Offline page checks: do not touch the collector, real caches or paid services."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from src.config import PROJECT_ROOT
from src.data_loader import DEMO_DATA_LABEL, REAL_DATA_LABEL
from src.daily_snapshots import articles_to_dataframe


class DashboardTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("src.monitor_ui.MONITOR_DB", Path(folder) / "unpopulated.sqlite"))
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

    def test_balance_includes_support_and_omits_uncovered_sectors(self):
        from src.ui_helpers import sector_balance_chart

        rows = pd.DataFrame([
            dict(sector="Energy", optimism=10, fear=35, article_count=5, event_count=4),
            dict(sector="Technology", optimism=60, fear=12, article_count=7, event_count=6),
            dict(sector="Materials", optimism=0, fear=0, article_count=0, event_count=0),
        ])
        fig = sector_balance_chart(rows)
        self.assertEqual(list(fig.data[0].x), [48, -25])
        self.assertEqual(list(fig.data[0].y), ["Technology", "Energy"])
        self.assertEqual(list(fig.data[0].customdata[0])[-2:], [7, 6])
        left, right = fig.layout.xaxis.range
        self.assertEqual(left, -right)
        self.assertGreater(right, 48)

    def test_macro_only_overview_does_not_draw_empty_sector_charts(self):
        with patch("src.ui_helpers.load_dashboard_history", return_value=self.frame.assign(sector="Unmapped")):
            app = self.page("1_Market_Overview.py", REAL_DATA_LABEL)
            self.assertFalse(app.get("plotly_chart"))
            self.assertTrue(any("unmapped" in x.value.lower() for x in app.info))

    def test_article_links_tolerate_missing_titles_and_keep_links_inside_the_label(self):
        from src.ui_helpers import article_url, markdown_article_link

        self.assertEqual(markdown_article_link(pd.NA, float("nan")), "Untitled")
        self.assertEqual(article_url("https://news.test/page(1)?a=b&c=d"), "https://news.test/page%281%29?a=b&c=d")
        for bad in ("ftp://test", "https://", "https://[broken", "https://user@news.test", "https://test/\nfoo"):
            self.assertEqual(article_url(bad), "")
        self.assertNotIn("](https://other", markdown_article_link("news](https://other)", None))

    def test_demo_replays_without_live_dates_and_stops_before_empty_detail(self):
        app = self.page("1_Market_Overview.py", DEMO_DATA_LABEL)
        self.assertEqual(app.metric[0].value, "1")
        self.assertIn("Demo replay", app.info[0].value)
        with patch("src.ui_helpers.load_dashboard_history", return_value=self.frame.head(0)):
            detail = self.page("3_Sector_Detail.py", DEMO_DATA_LABEL)
            self.assertFalse(detail.selectbox)
            self.assertTrue(detail.info)

    def test_sparse_archive_offers_an_explicit_non_daily_comparison(self):
        older = self.frame.copy()
        for field in ("published_at", "collected_at"):
            older[field] -= pd.Timedelta(days=4)
        older["p_positive"] = 0.4
        with patch("src.ui_helpers.load_dashboard_history",
                   return_value=pd.concat([older, self.frame], ignore_index=True)):
            app = self.page("1_Market_Overview.py", REAL_DATA_LABEL)
            self.assertFalse(any(x.delta for x in app.metric))
            app.toggle[0].set_value(True).run()
            self.assertFalse(app.exception)
            self.assertTrue(any("28.0" in x.delta for x in app.metric))
            self.assertTrue(any("96" in x.value and "hours apart" in x.value for x in app.caption))

    def test_explorer_never_shows_nan_as_a_risk(self):
        app = self.page("4_Article_Explorer.py", REAL_DATA_LABEL)
        risks = next(x for x in app.multiselect if x.label == "Risk category")
        self.assertEqual(risks.options, ["No risk"])
        self.assertFalse(risks.set_value(["No risk"]).run().exception)

    def test_date_selection_in_progress_and_cleared(self):
        earlier = self.frame.copy()
        earlier["published_at"] -= pd.Timedelta(days=1)
        frame = pd.concat([self.frame, earlier], ignore_index=True)
        with patch("src.ui_helpers.load_dashboard_history", return_value=frame):
            app = self.page("4_Article_Explorer.py", REAL_DATA_LABEL)
            start, end = app.date_input[0].value
            for selection, count in [((start,), "1"), ((), "2"), ((start, end), "2")]:
                app.date_input[0].set_value(selection).run()
                self.assertFalse(app.exception)
                self.assertEqual(app.metric[0].value, count)

    def test_filters_before_grouping_and_empty_grouped_table(self):
        frame = pd.concat([self.frame] * 2, ignore_index=True)
        frame["source"] = ["A;B", "A"]
        frame["publisher"] = ["Desk | Wire", "Desk"]
        frame["risk_category"] = ["policy;rates", ""]
        frame["title"] = ["Stock [XYZ]", "Another story"]
        frame["body_text"] = "private analysis text"
        with patch("src.ui_helpers.load_dashboard_history", return_value=frame):
            app = self.page("4_Article_Explorer.py", REAL_DATA_LABEL)
            app.checkbox[1].check()
            for label, option in [("News source", "B"), ("Publisher", "Wire"), ("Risk category", "rates")]:
                next(x for x in app.multiselect if x.label == label).set_value([option])
            app.text_input[0].set_value("[xyz]").run()
            self.assertFalse(app.exception)
            self.assertEqual(app.metric[0].value, "1")
            self.assertTrue(any("Stock" in item.value for item in app.markdown))
            next(x for x in app.radio if x.label == "Result view").set_value("Full table")
            app.text_input[0].set_value("private analysis text").run()
            self.assertFalse(app.exception)
            self.assertEqual(app.metric[0].value, "0")
            self.assertTrue(app.info)

    def test_cards_paginate_and_restart_on_search(self):
        frame = pd.concat([self.frame] * 54, ignore_index=True)
        frame["title"] = [f"Story {i:02}" for i in range(len(frame))]
        with patch("src.ui_helpers.load_dashboard_history", return_value=frame):
            app = self.page("4_Article_Explorer.py", REAL_DATA_LABEL)
            app.number_input[0].set_value(app.number_input[0].max).run()
            self.assertTrue(any("Story 53" in item.value for item in app.markdown))
            app.text_input[0].set_value("Story 0").run()
            self.assertFalse(app.exception)
            self.assertEqual(app.metric[0].value, "10")
            self.assertTrue(any("Story 00" in item.value for item in app.markdown))

    def test_select_collection_day_excludes_later_backfills_even_in_history(self):
        frame = pd.concat([self.frame] * 4, ignore_index=True)
        frame["collected_at"] += pd.to_timedelta([0, 1, 24, 25], unit="h")
        frame["title"] = ["Early", "At cutoff", "Backfill", "Failed"]
        frame.loc[3, "processing_error"] = "invalid"
        with patch("src.ui_helpers.load_dashboard_history", return_value=frame), \
                patch("src.data_loader.has_real_articles", return_value=True), \
                patch("src.brief_generator.read_latest_brief", return_value={
                    "content": "Future brief", "metadata": {"data_window_end": "2020-01-02T13:00:00Z"}
                }):
            app = AppTest.from_file(str(PROJECT_ROOT / "app.py"), default_timeout=20).run()
            self.assertFalse(app.exception)
            replay = next(x for x in app.sidebar.selectbox if x.label == "Analysis cutoff")
            self.assertEqual(len(replay.options), 3)
            replay.select_index(2).run()
            self.assertFalse(app.exception)
            self.assertEqual(app.metric[0].value, "2")
            self.assertFalse(any("Future brief" in x.value for x in app.markdown))
            app.switch_page("pages/4_Article_Explorer.py").run()
            app.checkbox[0].check().run()
            self.assertFalse(app.exception)
            self.assertEqual(app.metric[0].value, "2")
            self.assertFalse(any("Backfill" in x.value for x in app.markdown))

    def test_comparison_can_switch_windows_and_filter_out_small_samples(self):
        app = self.page("2_Sector_Comparison.py", REAL_DATA_LABEL)
        app.selectbox[0].set_value(1).run()
        self.assertFalse(app.exception)
        self.assertTrue(app.dataframe[0].value["Previous"].isna().all())
        app.selectbox[2].set_value(5).run()
        self.assertFalse(app.exception)
        self.assertTrue(any("Lower the minimum" in msg.value for msg in app.info))

    def test_drilldown_preserves_sector_exact_window_and_event_evidence(self):
        frame = pd.concat([self.frame] * 4, ignore_index=True)
        frame["sector"] = ["Energy", "Energy", "Energy", "Technology"]
        frame["title"] = ["Representative", "Reprint", "Earlier", "Unrelated"]
        frame["published_at"] -= pd.to_timedelta([0, 1, 24, 0], unit="h")
        frame["risk_intensity"] = [73, 97, 27, 16]
        frame["risk_evidence"] = ["Matched evidence", "Other report", "Past risk", "Other sector"]
        frame["sentiment_score"] = -0.5
        with patch("src.ui_helpers.load_dashboard_history", return_value=frame), \
                patch("streamlit.switch_page") as navigate:
            app = self.page("2_Sector_Comparison.py", REAL_DATA_LABEL)
            app.selectbox[0].set_value(1).run()
            app.selectbox(key="inspect_target").set_value("Energy")
            app.button(key="inspect").click().run()
            navigate.assert_called_once_with("pages/3_Sector_Detail.py")
            detail = AppTest.from_file(str(PROJECT_ROOT / "pages/3_Sector_Detail.py"))
            detail.session_state["inspect_request"] = app.session_state["inspect_request"]
            detail.run()
            self.assertFalse(detail.exception)
            self.assertEqual(detail.selectbox(key="detail_sector").value, "Energy")
            self.assertTrue(any("Matched evidence" in x.value for x in detail.caption))
            self.assertFalse(any("Other report" in x.value for x in detail.caption))
            detail.button(key="open_reports").click().run()
            navigate.assert_called_with("pages/4_Article_Explorer.py")
            explorer = AppTest.from_file(str(PROJECT_ROOT / "pages/4_Article_Explorer.py"))
            explorer.session_state["report_focus"] = detail.session_state["report_focus"]
            explorer.run()
            self.assertFalse(explorer.exception)
            self.assertEqual(explorer.metric[0].value, "2")
            explorer.button(key="clear_focus").click().run()
            self.assertEqual(explorer.metric[0].value, "4")

    def test_evaluation_disables_resampling_when_existing_labels_cannot_be_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "annotation_blind.csv"
            path.write_bytes(b"")
            with patch("src.config.ANNOTATION_BLIND_PATH", path):
                app = AppTest.from_file(str(PROJECT_ROOT / "pages/5_Evaluation.py"), default_timeout=20).run()
                self.assertFalse(app.exception)
                self.assertTrue(next(x for x in app.button if x.label.startswith("Generate ")).disabled)
                self.assertTrue(any("resampling is unavailable" in x.value for x in app.warning))
                self.assertEqual(path.read_bytes(), b"")

    def test_reader_actions_filter_without_changing_article_archive(self):
        with patch.dict("os.environ", {"DASHBOARD_LOCAL": "0"}):
            app = self.page("1_Market_Overview.py", REAL_DATA_LABEL)
            app.button(key="save_old").click().run()
            next(x for x in app.radio if x.label == "阅读顺序").set_value("收藏").run()
            self.assertEqual(app.button(key="save_old").label, "取消收藏")
            app.button(key="read_old").click().run()
            next(x for x in app.radio if x.label == "阅读顺序").set_value("未读").run()
            self.assertFalse(app.exception)
            self.assertTrue(any("没有事件" in msg.value for msg in app.info))
            self.assertNotIn("seen", self.frame.columns)

    def test_queue_pagination_supports_traversal_and_resets_on_filter(self):
        frame = pd.concat([self.frame] * 9, ignore_index=True)
        frame["event_id"] = frame["article_id"] = [f"event{i}" for i in range(len(frame))]
        with patch("src.ui_helpers.load_dashboard_history", return_value=frame), \
                patch.dict("os.environ", {"DASHBOARD_LOCAL": "0"}):
            app = self.page("1_Market_Overview.py", REAL_DATA_LABEL)
            app.button(key="next").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(app.number_input(key="read_page").value, 2)
            next(x for x in app.radio if x.label == "阅读顺序").set_value("最新").run()
            self.assertEqual(app.number_input(key="read_page").value, 1)
