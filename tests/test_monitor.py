from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from src import monitor, monitor_ui
from src.config import PROJECT_ROOT
from src.monitor_rules import attribution, headline_features


END = pd.Timestamp("2026-06-20T12:00:00Z")


def row(i, title, source="wire", *, hours=1, delay=0, **kwargs):
    pub = END - pd.Timedelta(hours=hours)
    return {**dict(article_id=str(i), title=title, source=source, publisher=source, summary="",
                   url=f"https://example.test/{i}", published_at=pub, language="en",
                   collected_at=pub + pd.Timedelta(hours=delay), sentiment_score=0, risk_intensity=0),
            **kwargs}


def analyze(*items, hours=24):
    groups = monitor.thread_reports(monitor.combine(pd.DataFrame(items), pd.DataFrame(), END))
    return groups, monitor.situations(groups, END, hours)


class MonitorTests(unittest.TestCase):
    def test_cutoff_before_merge_and_before_scoring(self):
        a = row(1, "Apple recalls devices in Europe", "one")
        b = dict(a, source="two", publisher="two", collected_at=END + pd.Timedelta(minutes=1))
        bad = dict(row(2, "invalid row"), processing_error="invalid")
        earlier = dict(a, collected_at=a["published_at"] - pd.Timedelta(minutes=5))
        combined = monitor.combine(pd.DataFrame([b, bad]), pd.DataFrame([earlier, a]), END)
        self.assertEqual(len(combined), 1)
        self.assertFalse(combined.scored.iloc[0])
        self.assertEqual(combined.source.iloc[0], "one")
        groups = monitor.thread_reports(combined)
        self.assertIsNone(groups["1"][0]["tone"])
        combined = monitor.combine(pd.DataFrame([b]), pd.DataFrame([a]), END + pd.Timedelta(hours=1))
        self.assertEqual(combined.source.iloc[0], "one;two")
        self.assertEqual(combined.collected_at.iloc[0], a["collected_at"])
        self.assertTrue(combined.scored.iloc[0])

    def test_bilingual_rule_evidence_and_false_friends(self):
        actors, places, tags, phase = headline_features("丰田回应日本市场召回50191辆汽车对全年利润的影响")
        self.assertIn("Toyota", actors)
        self.assertEqual(tags["业绩与展望"], "利润")
        self.assertIn("日本", places)
        self.assertEqual(phase, "回应/行动")
        self.assertEqual(headline_features("Nvidia denies data breach")[3], "否认/更正")
        self.assertFalse(headline_features("球队决定召回租借球员")[2])
        self.assertNotIn("美国", headline_features("Tell us what happened")[1])
        self.assertFalse(headline_features("CEO recalls how the company started")[2])
        self.assertIn("Apple", headline_features("苹果公司传出裁员消息")[0])

    def test_syndication_publisher_families_and_denials_limit_escalation(self):
        self.assertEqual(attribution("CNBC Business RSS;CNBC Top News RSS", "")[0], ("cnbc",))
        self.assertFalse(attribution("Yahoo Finance RSS", "Yahoo Finance RSS")[0])
        self.assertEqual(attribution("Google News Markets RSS", "KStation | News Channel 5")[0], ("kstation",))
        title = "Company files for bankruptcy after bond payment failure"
        base = row(1, title, event_id="alert")
        copy = row(2, title + " - AP", "AP", event_id="alert")
        same = row(3, "Updated: Bankruptcy filing", "second", url=base["url"] + "?utm_campaign=test",
                   event_id="alert")
        _, repeat = analyze(base, copy, same)
        self.assertEqual(repeat.iloc[0].priority, "P2")
        self.assertEqual(repeat.iloc[0].support, 1)
        update = row(4, "Company confirms bankruptcy filing", "other", event_id="alert")
        _, alert = analyze(base, update)
        self.assertEqual(alert.iloc[0].priority, "P1")
        correction = row(5, "Company denies bankruptcy filing", "third", event_id="alert")
        _, revised = analyze(base, update, correction)
        self.assertEqual(revised.iloc[0].priority, "P2")
        self.assertIn("含否认或更正", revised.iloc[0].reasons)
        self.assertNotEqual(revised.iloc[0].fingerprint, alert.iloc[0].fingerprint)

    def test_community_is_a_lead_not_corroboration(self):
        a = row(1, "A bank files for bankruptcy", event_id="c")
        b = row(2, "Ask: another bank bankruptcy?", "Hacker News Frontpage", event_id="c")
        _, events = analyze(a, b)
        self.assertEqual(events.iloc[0].priority, "P2")
        self.assertEqual(events.iloc[0].support, 1)
        _, events = analyze(row(3, "SEC charges issuer with insider trading", "SEC Releases"))
        self.assertEqual(events.iloc[0].priority, "P1")

    def test_same_size_correction_invalidates_cached_threads(self):
        frame = monitor.combine(pd.DataFrame([row(1, "Apple recalls devices")]), pd.DataFrame(), END)
        original = monitor_ui._threads(frame)
        frame.loc[0, "title"] = "Apple denies product recall"
        revised = monitor_ui._threads(frame)
        self.assertNotEqual(original["1"][0]["phase"], revised["1"][0]["phase"])
        self.assertEqual(revised["1"][0]["phase"], "否认/更正")

    def test_thread_guards_and_related_across_languages(self):
        first = row(1, "Acme Files Chapter 11 Bankruptcy, Customers See No Changes")
        second = row(2, "Cable Giant Acme Files for Chapter 11 Bankruptcy", "wire2")
        _, linked = analyze(first, second)
        self.assertEqual(len(linked), 1)
        a = "甲乙科技:涉嫌信息披露违法违规被证监会立案"
        b = "丙丁集团:涉嫌信息披露违法违规被证监会立案"
        _, separate = analyze(row(3, a), row(4, b), row(5, a, hours=200), hours=240)
        self.assertEqual(len(separate), 3)
        groups, events = analyze(row(6, "Tesla earnings fall"), row(7, "特斯拉净利润下降", language="zh"))
        self.assertEqual(len(events), 2)
        self.assertEqual(monitor.related(groups, "6")[0][1], "7")

    def test_search_cannot_stitch_different_reports_or_leak_body(self):
        a = row(1, "Company recalls products", "wire", body_text="PRIVATE_CONTENT", event_id="x")
        b = row(2, "Warehouse update", "another", language="zh", event_id="x", url="javascript:bad")
        groups, events = analyze(a, b)
        story = events.iloc[0]
        rows = groups[story.key]
        self.assertFalse(monitor.matches(rows, story.ids, "private_content"))
        self.assertFalse(monitor.matches(rows, story.ids, "recall", filters={"languages": ["zh"]}))
        self.assertTrue(monitor.matches(rows, story.ids, "update,产品", filters={"languages": ["zh"]}))
        doc = json.dumps(monitor.dossier(story, rows, END, 24), allow_nan=False)
        self.assertNotIn("PRIVATE_CONTENT", doc)
        self.assertNotIn("javascript", doc)

    def test_comparable_windows_and_missing_baselines(self):
        items = []
        for day in range(4):
            for j in range(20):
                title = "Bankruptcy" if j < (6 if not day else 1) else "Profits"
                items.append(row(f"{day}-{j}", f"{title} {day} {j}", hours=day*24+1))
        groups, _ = analyze(*items)
        table = monitor.shifts(groups, END, 24, "actions")
        bankruptcy = table.set_index("value").loc["偿债与破产"]
        self.assertAlmostEqual(bankruptcy.baseline, .05)
        self.assertTrue(bankruptcy.spike)
        for item in items[-20:]:
            item["collected_at"] = END  # backfilled, not visible in that earlier window
        groups, _ = analyze(*items)
        table = monitor.shifts(groups, END, 24, "actions")
        self.assertTrue(table.baseline.isna().all())
        self.assertFalse(table.spike.any())

    def test_two_clocks_active_window_and_reopening(self):
        previous = END - pd.Timedelta(hours=2)
        groups, _ = analyze(row(1, "Old", hours=24, event_id="x"),
                            row(2, "Recent", hours=3, delay=2, event_id="x"),
                            row(3, "Right", hours=0), row(4, "Later", delay=4))
        events = monitor.situations(groups, END, 24, previous)
        self.assertEqual(set(events.change), {"有跟进", "新发现"})
        self.assertEqual(events.reports.sum(), 2)
        bins, _, late, invalid = monitor.propagation(groups, events, END, 24)
        self.assertEqual((late, invalid), (1, 0))
        self.assertEqual(bins.iloc[-1].arrived, 1)
        self.assertEqual(bins.iloc[-2].arrived, 1)
        self.assertEqual(bins.iloc[-4].published, 1)
        self.assertEqual(bins.published.sum(), bins.arrived.sum())

    def test_ui_search_review_replay_and_views(self):
        frame = pd.DataFrame([row(1, "Tesla earnings report", "wire"),
                              row(2, "Company earnings in China", "wire")])
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"DASHBOARD_LOCAL": "0"}), \
             patch.object(monitor_ui, "MONITOR_DB", Path(folder)/"test.sqlite"), \
             patch("src.ui_helpers.load_dashboard_history", return_value=frame):
            app = AppTest.from_file(str(PROJECT_ROOT / "pages/0_Monitor.py"), default_timeout=20)
            app.session_state["replay_as_of"] = END.isoformat()
            app.run()
            self.assertFalse(app.exception)
            self.assertEqual(app.metric[0].value, "2")
            app.text_input(key="watch_Real news").set_value("Tesla").run()
            app.button(key="review_event").click().run()
            app.radio(key="triage").set_value("已复核").run()
            self.assertEqual(app.button(key="review_event").label, "撤回复核")
            for view in ("传播分析", "维度异动", "采集质量", "预警记录", "覆盖核对"):
                app.radio(key="monitor_view").set_value(view).run()
                self.assertFalse(app.exception)
                self.assertFalse(app.error)
