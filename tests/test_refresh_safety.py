from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from filelock import FileLock

from src import article_pipeline, brief_generator as briefs, data_loader
from src import daily_snapshots as snapshots
from src import news_collector as rss
from src.data_loader import DEMO_DATA_LABEL, REAL_DATA_LABEL
from src.preprocessing import read_article_csv, write_article_csv


def sample(now: datetime, name: str = "a") -> dict:
    return dict(article_id=name, event_id=name, title="Oil prices gain.", source="wire",
                publisher="wire", sector="Energy", published_at=now - timedelta(hours=1),
                collected_at=now, agg_weight=1.0, risk_intensity=20.0, uncertainty=0.0,
                p_positive=0.8, p_neutral=0.1, p_negative=0.1, sentiment_score=0.7)


class RefreshSafetyTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.now = datetime(2026, 12, 16, 18, tzinfo=UTC)
        for module, attrs in [
            (article_pipeline, ["ERROR_RECORDS_PATH", "REAL_PROCESSED_ARTICLES_PATH"]),
            (data_loader, ["REAL_PROCESSED_ARTICLES_PATH"]),
            (rss, ["RAW_ARTICLES_PATH", "REAL_PROCESSED_ARTICLES_PATH"]),
            (briefs, ["LATEST_BRIEF_PATH", "BRIEF_ARCHIVE_DIR"]),
            (snapshots, ["MARKET_DAILY_SCORES_PATH", "SECTOR_DAILY_SCORES_PATH"]),
        ]:
            for attr in attrs:
                stack.enter_context(patch.object(module, attr, self.root / getattr(module, attr).name))
        stack.enter_context(patch.object(briefs, "_local_now", return_value=self.now))
        stack.enter_context(patch.object(rss, "require_dependencies"))
        self.fetch = stack.enter_context(patch.object(rss, "fetch_feed", return_value=([], "timeout")))
        self.model = stack.enter_context(patch.object(briefs, "generate_llm_brief", return_value={"content": "test"}))

    def test_explicit_replay_reads_only_a_known_brief_of_the_right_source(self):
        archive = briefs.BRIEF_ARCHIVE_DIR
        archive.mkdir()
        for date, end, generated, source, title in [
            ("2026-12-10", 10, 10, REAL_DATA_LABEL, "Older"),
            ("2026-12-13", 14, 14, REAL_DATA_LABEL, "Matched"),
            ("2026-12-14", 13, 14, REAL_DATA_LABEL, "Earlier window"),
            ("2026-12-15", 15, 15, DEMO_DATA_LABEL, "Demo"),
            ("2026-12-16", 16, 19, REAL_DATA_LABEL, "Published later"),
            ("2026-12-17", 19, 17, REAL_DATA_LABEL, "Later cutoff"),
        ]:
            (archive / f"{date}.md").write_text(
                f"---\ndata_source: {source}\ndata_window_end: 2026-12-16T{end}:00:00Z\n"
                f"generated_at: 2026-12-16T{generated}:00:00Z\n---\n{title}", encoding="utf-8-sig",
            )
        (archive / "2026-12-18.md").write_bytes(b"\xff\x00")
        result = briefs.read_brief_as_of(REAL_DATA_LABEL, self.now)
        self.assertEqual(result["content"], "Matched")
        self.assertFalse(briefs.read_brief_as_of(REAL_DATA_LABEL, self.now - timedelta(days=1))["content"])
        self.model.assert_not_called()
        self.assertFalse(briefs.LATEST_BRIEF_PATH.exists())

    def test_unreadable_latest_brief_does_not_trigger_automatic_generation(self):
        briefs.LATEST_BRIEF_PATH.write_bytes(b"\xff")
        with patch.object(briefs, "BRIEF_GENERATION_HOUR_LOCAL", 0), \
             patch.object(briefs, "load_articles", return_value=pd.DataFrame([sample(self.now)])):
            result = briefs.generate_daily_brief()
        self.assertEqual(result["status"], "skipped")
        self.assertIn("verify", result["message"])
        self.model.assert_not_called()
        self.assertEqual(briefs.LATEST_BRIEF_PATH.read_bytes(), b"\xff")

    def test_total_outage_preserves_history_then_all_duplicate_feed_is_not_an_outage(self):
        article = {key: str(value) for key, value in sample(self.now).items()}
        article["url"] = "https://example.org/a"
        write_article_csv(rss.RAW_ARTICLES_PATH, [article])
        before = rss.RAW_ARTICLES_PATH.read_bytes()
        with patch.object(rss, "write_pipeline_outputs") as publish, \
             patch.object(rss, "process_articles_incremental") as process, \
             patch.object(rss, "maybe_generate_daily_brief") as gate, \
             patch("src.fulltext_fetcher.fetch_and_rescore_fulltext") as fulltext:
            result = rss.collect_rss_news()
            self.assertTrue(result["all_failed"])
            self.assertEqual(result["successful_feed_count"], 0)
            self.assertEqual(before, rss.RAW_ARTICLES_PATH.read_bytes())
            self.assertFalse((self.root / "backups").exists())
            process.assert_not_called()
            publish.assert_not_called()
            fulltext.assert_not_called()
            gate.assert_not_called()
        self.fetch.return_value = ([article], None)
        result = rss.collect_rss_news(process=False)
        self.assertFalse(result["all_failed"])
        self.assertEqual(result["new_record_count"], 0)

    def test_unreadable_history_is_not_an_empty_database(self):
        for data in [b"article_id,title\nold,\xff", b"bad,header\n1,2\n",
                     b'article_id,title\nid,"unterminated', b"article_id,title\nid\n"]:
            with self.subTest(data=data):
                rss.RAW_ARTICLES_PATH.write_bytes(data)
                with self.assertRaises(ValueError):
                    read_article_csv(rss.RAW_ARTICLES_PATH)
        path = snapshots.MARKET_DAILY_SCORES_PATH
        path.write_bytes(b"snapshot_date,score\nold,\xff")
        with self.assertRaises(ValueError):
            snapshots._upsert_rows(path, ["snapshot_date"], [{"snapshot_date": "today"}], ["snapshot_date"])
        self.assertEqual(path.read_bytes(), b"snapshot_date,score\nold,\xff")

    def test_overlapping_runs_cannot_fetch_or_charge_twice(self):
        with FileLock(str(rss.RAW_ARTICLES_PATH) + ".lock"):
            with self.assertRaisesRegex(RuntimeError, "already running"):
                rss.collect_rss_news()
            self.fetch.assert_not_called()
        with FileLock(str(briefs.LATEST_BRIEF_PATH) + ".lock"):
            self.assertEqual(briefs.generate_daily_brief(force=True)["status"], "skipped")
            self.model.assert_not_called()

    def test_partial_failure_and_same_day_recovery_end_to_end(self):
        now = datetime.now(UTC).replace(microsecond=0)
        feed = rss.FeedConfig("wire", "https://example.org/feed", 1.0, 10, False)
        record = rss.entry_to_record({
            "title": "Oil prices gain.", "summary": "Refiners face weak demand.",
            "link": "https://example.org/test",
        }, feed, now.isoformat())
        self.fetch.side_effect = lambda config: ([record], None) if config.source == "wire" else ([], "offline")
        missing = rss.FeedConfig("missing", "https://example.org/offline", 1.0, 10, False)
        with patch.object(rss, "build_feed_configs", return_value=[missing, feed]), \
             patch("src.fulltext_fetcher.fetch_and_rescore_fulltext",
                   side_effect=lambda rows: {"records": rows, "rescored_count": 0}), \
             patch("src.sentiment_model.score_sentences_finbert", return_value=None), \
             patch.object(briefs, "_local_now", return_value=now), \
             patch.object(briefs, "BRIEF_GENERATION_HOUR_LOCAL", 0):
            first = rss.collect_rss_news()
            second = rss.collect_rss_news()
        self.assertEqual(first["new_record_count"], 1)
        self.assertEqual(first["failed_feed_count"], 1)
        self.assertEqual(first["brief_result"]["status"], "generated")
        self.assertEqual(second["brief_result"]["status"], "skipped")
        self.assertEqual(second["reused_count"], 1)
        self.assertEqual(len(pd.read_csv(snapshots.MARKET_DAILY_SCORES_PATH)), 2)
        self.assertEqual(len(pd.read_csv(snapshots.SECTOR_DAILY_SCORES_PATH)), 22)
        self.assertEqual(read_article_csv(rss.REAL_PROCESSED_ARTICLES_PATH)[0]["sector"], "Energy")
        self.assertEqual(self.model.call_count, 1)

    def test_stale_snapshots_and_bad_cached_file_do_not_publish(self):
        rows = [sample(datetime.now(UTC) - timedelta(days=2))]
        self.assertEqual(snapshots.write_daily_snapshots(rows, REAL_DATA_LABEL)["market_rows"], 0)
        self.assertFalse(snapshots.MARKET_DAILY_SCORES_PATH.exists())
        snapshots.MARKET_DAILY_SCORES_PATH.write_bytes(b"snapshot_date,a\nold,\xff")
        with self.assertRaises(ValueError):
            snapshots.write_daily_snapshots([sample(datetime.now(UTC))], REAL_DATA_LABEL)
        self.assertFalse(snapshots.SECTOR_DAILY_SCORES_PATH.exists())
        snapshots.MARKET_DAILY_SCORES_PATH.write_text("wrong,columns\n1,2\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            snapshots.write_daily_snapshots([sample(datetime.now(UTC))], REAL_DATA_LABEL)
        self.assertFalse(snapshots.SECTOR_DAILY_SCORES_PATH.exists())

    def test_empty_window_never_calls_model_or_consumes_daily_slot(self):
        stale = pd.DataFrame([sample(self.now - timedelta(days=32))])
        fresh = pd.DataFrame([sample(self.now)])
        with patch.object(briefs, "load_articles", side_effect=[stale, fresh]):
            self.assertEqual(briefs.generate_daily_brief()["status"], "skipped")
            self.model.assert_not_called()
            self.assertFalse(briefs.LATEST_BRIEF_PATH.exists())
            self.assertEqual(briefs.generate_daily_brief()["status"], "generated")
            self.assertEqual(briefs.generate_daily_brief()["status"], "skipped")
        self.model.assert_called_once()

    def test_demo_is_isolated_and_never_used_to_publish_a_real_brief(self):
        with patch.object(briefs, "load_articles", return_value=pd.DataFrame()) as load:
            self.assertEqual(briefs.generate_daily_brief(force=True)["status"], "skipped")
            load.assert_called_once()
        with patch.object(briefs, "load_articles", return_value=pd.DataFrame([sample(self.now)])):
            self.assertEqual(briefs.generate_daily_brief(DEMO_DATA_LABEL)["status"], "generated")
            self.assertFalse(briefs.read_latest_brief(REAL_DATA_LABEL)["content"])
            self.assertEqual(briefs.generate_daily_brief(REAL_DATA_LABEL)["status"], "generated")
            for source in (REAL_DATA_LABEL, DEMO_DATA_LABEL):
                self.assertEqual(briefs.read_latest_brief(source)["metadata"]["data_source"], source)
