"""Regression checks for finance-only ingestion, views, alerts and the old inbox."""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from src import data_loader, monitor_store as db, news_collector as rss
from src.finance_scope import evidence, relevant
from src.monitor import combine, situations, thread_reports

END = pd.Timestamp("2026-12-18T12:00Z")


def make_item(config, name, title):
    record = rss.entry_to_record(
        {"title": title, "link": "https://example.org/" + name, "published": "2026-12-18T11:45:00Z"},
        config, "2026-12-18T11:50:00+00:00")
    record["article_id"] = name
    return record


class FinanceScopeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(rss, "RAW_ARTICLES_PATH", root / "raw_articles.csv"))
        self.path = rss.monitor_path()
        self.wire = rss.FeedConfig("Wire", "https://example.org/rss", 1, 100, False)
        self.stock = make_item(self.wire, "stock", "Shares of the company fall after a product recall")
        self.other = make_item(self.wire, "other", "Toyota recalls vehicles for a safety defect")

    def test_financial_context_not_a_brand_code_or_generic_risk(self):
        for story in ("苹果发布新手机", "全市暴雨停课", "某学校被立案调查", "Tesla recalls vehicles",
                      "消费者投诉产品质量", "AI model beats benchmark", "Sports club fined for misconduct"):
            self.assertFalse(relevant(dict(title=story, source="Yahoo Finance RSS",
                                           tickers="AAPL", sector="Technology", risk_intensity=97)), story)
        for story in ("美联储发布利率决议", "公司因召回下调全年利润预期", "美债收益率上行",
                      "原油期货受供应冲击上涨", "证监会调查上市公司", "A股放量上涨",
                      "Bond yields rise after inflation report", "Bank run hits regional lender",
                      "AI capex dents quarterly earnings", "SEC charges issuer with accounting fraud"):
            self.assertTrue(relevant(dict(title=story)), story)
        self.assertTrue(relevant(self.stock))
        self.assertFalse(relevant(self.other))
        self.assertTrue(evidence("New product", "The stock price fell", "Wire"))
        self.assertFalse(evidence("New product - Wall Street Journal", "Related: earnings rise",
                                  "Google News Business RSS", "Wall Street Journal"))
        self.assertTrue(evidence("Chair publishes statement", "", "Fed Releases"))

    def test_finance_only_live_archive_and_safe_historical_evaluation(self):
        frame = pd.DataFrame([self.stock, self.other])
        with patch.object(data_loader, "load_real_articles", return_value=frame):
            view = data_loader.load_articles(load_all_history=True)
            self.assertEqual(view.article_id.tolist(), ["stock"])
            self.assertEqual(len(frame), 2)
            groups = thread_reports(combine(view, pd.DataFrame(), END))
            self.assertEqual(situations(groups, END, 24).iloc[0].actions, ("股票与指数",))

    def test_old_alerts_and_general_queue_cannot_enter_finance_ledger(self):
        legacy = self.path.with_name("observations.sqlite")
        states = db.initialize(legacy)
        disabled = rss.FeedConfig("Old community", "https://example.org/old", 1, 10, False)
        records = [self.stock, self.other]
        db.record_poll(legacy, [self.wire, disabled], [db.FeedResult(records),
                       db.FeedResult([make_item(disabled, "old", "Stock news")])], states, "fast", 0)
        with closing(db.connect(legacy)) as conn, conn:
            conn.execute("INSERT INTO alerts(detected,thread,change,priority,title) VALUES(?,?,?,?,?)",
                         ("2026-12-18T11:50:00+00:00", "old", "new", "P1", "Off-topic alert"))
        before = legacy.read_bytes()
        db.initialize(self.path)
        db.import_finance_history(self.path, [self.wire])
        mark, queue = db.pending_records(self.path)
        self.assertEqual([item["article_id"] for item in queue], ["stock"])
        self.assertFalse(db.alert_history(self.path, END, 24))
        self.assertFalse(db.poll_times(self.path))
        db.delivered(self.path, mark)
        db.import_finance_history(self.path, [self.wire])
        self.assertFalse(db.pending_records(self.path)[1])
        self.assertEqual(db.recent(self.path, END).article_id.tolist(), ["stock"])
        self.assertEqual(legacy.read_bytes(), before)

    def test_only_off_topic_is_healthy_but_never_publishes(self):
        with patch.object(rss, "build_feed_configs", return_value=[self.wire]), \
             patch.object(rss, "fetch_feed", return_value=([self.other], None)), \
             patch.object(rss, "process_articles_incremental") as process:
            stats = rss.fast_scan()
            self.assertEqual((stats["ok"], stats["filtered"], stats["kept"]), (1, 1, 0))
            self.assertFalse(stats["alerts"])
            result = rss.collect_rss_news(generate_brief=False)
            self.assertEqual(result["successful_feed_count"], 1)
            self.assertEqual(result["new_record_count"], 0)
            process.assert_not_called()
            self.assertFalse(rss.RAW_ARTICLES_PATH.exists())
            self.assertTrue(db.recent(self.path, END).empty)
