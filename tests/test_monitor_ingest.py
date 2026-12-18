"""Offline feed contracts and recoverable, exactly-once handoff to the existing CSV merger."""
from __future__ import annotations

import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Lock
from time import sleep
from unittest.mock import MagicMock, patch

import pandas as pd
from filelock import FileLock, Timeout

from src import monitor_store as db
from src import news_collector as rss
from src.preprocessing import read_article_csv


def feed(name="wire", **kw):
    return rss.FeedConfig(name, "https://news.test/" + name, 1.0, 2, False, **kw)


def entry(config, key="a"):
    return rss.entry_to_record({"title": f"Earnings {key}", "link": f"https://test.invalid/{key}",
                                "published": "2026-01-01T00:00:00Z"}, config, "2026-01-01T02:00:00+00:00")


def response(status=200, raw=b"", **headers):
    r = MagicMock(status_code=status, headers=headers)
    r.__enter__.return_value = r
    r.iter_content.return_value = [raw]
    return r


class MonitorIngestTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(rss, "RAW_ARTICLES_PATH", folder/"raw.csv"))
        self.cfg = feed()
        self.path = rss.monitor_path()
        self.configs = self.enterContext(patch.object(rss, "build_feed_configs", return_value=[self.cfg]))

    def test_entry_isolation_limit_and_duplicate_fetch_validator(self):
        raw = b"""<rss version="2.0"><channel><title>wire</title>
        <item><title>bad</title><link>javascript:invalid</link></item>
        <item><title>Sports news</title><link>https://test.invalid/other</link></item>
        <item><title>Revenue A</title><link>https://test.invalid/A</link></item>
        <item><title>Revenue B</title><link>https://test.invalid/B</link></item>
        <item><title>Revenue C</title><link>https://test.invalid/C</link></item></channel></rss>"""
        with patch.object(rss.requests, "get", side_effect=[
            response(raw=raw, ETag='"rev1"'), response(304), response(429, **{"Retry-After": "300"}),
        ]) as get:
            first, second = rss.fast_scan(), rss.fast_scan()
            self.assertEqual((first["received"], first["kept"], first["new_observations"]), (5, 2, 2))
            self.assertEqual(first["filtered"], 1)
            self.assertEqual(second["unchanged"], 1)
            self.assertEqual(second["new_observations"], 0)
            self.assertEqual(get.call_args.kwargs["headers"]["If-None-Match"], '"rev1"')
            self.assertEqual(rss.fast_scan()["ok"], 0)
            self.assertEqual(rss.fast_scan()["ok"], 0)
            self.assertEqual(get.call_count, 3)
        with closing(db.connect(self.path)) as conn:
            self.assertEqual(tuple(conn.execute("SELECT invalid,truncated FROM samples WHERE poll=1").fetchone()), (1, 1))
        poll, health = db.health(self.path, pd.Timestamp.now(tz="UTC"))
        self.assertEqual(poll["mode"], "fast")
        self.assertEqual(health.iloc[0].error, "cooldown")
        self.assertEqual(health.iloc[0].streak, 1)
        self.assertFalse(rss.RAW_ARTICLES_PATH.exists())

    def test_language_discussion_and_later_feed_are_not_lost_or_mixed(self):
        zh = feed("zh", language="zh", monitor_only=True)
        public = feed("discussion", channel="community", monitor_only=True)
        self.configs.return_value = [self.cfg, zh, public]
        with patch.object(rss, "fetch_feed", side_effect=lambda c: ([entry(c, c.source)], None)):
            rss.fast_scan()
            mark, waiting = db.pending_records(self.path)
            self.assertEqual([r["source"] for r in waiting], ["wire"])
            self.configs.return_value = [feed("second")]
            rss.fast_scan()
            db.delivered(self.path, mark)
            self.assertEqual([r["source"] for r in db.pending_records(self.path)[1]], ["second"])
        end = pd.Timestamp("2026-01-01T02:00Z")
        self.assertTrue(db.recent(self.path, end - pd.Timedelta(seconds=1)).empty)
        self.assertEqual(len(db.recent(self.path, end)), 4)
        self.assertNotIn("body_text", db.recent(self.path, end))

    def test_capture_survives_outage_and_writer_failure_then_merges_once(self):
        with patch.object(rss, "fetch_feed", return_value=([entry(self.cfg)], None)) as get:
            rss.fast_scan()
            get.return_value = ([], "no news")
            self.assertTrue(rss.collect_rss_news(process=False)["all_failed"])
            self.assertFalse(rss.RAW_ARTICLES_PATH.exists())
            get.return_value = ([entry(self.cfg, "b")], None)
            with patch.object(rss, "write_article_csv", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    rss.collect_rss_news(process=False)
            self.assertEqual(len(db.pending_records(self.path)[1]), 2)
            self.assertEqual(rss.collect_rss_news(process=False)["new_record_count"], 2)
            self.assertEqual(rss.collect_rss_news(process=False)["new_record_count"], 0)
            self.assertEqual(len(read_article_csv(rss.RAW_ARTICLES_PATH)), 2)
            self.assertEqual(db.pending_records(self.path), (0, []))

    def test_failed_transaction_does_not_publish_etag_or_an_incomplete_batch(self):
        states = db.initialize(self.path)
        batch = db.FeedResult([entry(self.cfg)], etag="partial")
        with self.assertRaises(ValueError):
            db.record_poll(self.path, [self.cfg, feed("missing")], [batch], states, "fast", 1)
        self.assertEqual(db.initialize(self.path), {})
        self.assertEqual(db.pending_records(self.path), (0, []))
        self.assertEqual(db.health(self.path, pd.Timestamp.now(tz="UTC"))[0], {})

    def test_no_two_writers_and_host_concurrency_bound(self):
        db.initialize(self.path)
        with FileLock(str(self.path) + ".lock"):
            with self.assertRaises(Timeout):
                rss.fast_scan()
        lock, active, peak = Lock(), 0, 0

        def fetch(config):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            sleep(.005)
            with lock:
                active -= 1
            return [entry(config)], None

        with patch.object(rss, "RSS_PER_HOST", 2), patch.object(rss, "fetch_feed", side_effect=fetch):
            configs = [feed(str(i)) for i in range(10)]
            rss.poll_feeds(configs, fast=True)
            self.assertLessEqual(peak, 2)
            self.assertEqual([row["source"] for row in db.pending_records(self.path)[1]], [c.source for c in configs])

    def test_summary_digest_does_not_score_other_companies(self):
        row = rss.entry_to_record({"title": "Company success", "summary": "<ol><li>Company success</li>"
                                  "<li>Unrelated bankruptcy</li></ol>"}, feed("Google News test"),
                                  "2026-01-01T00:00:00Z")
        self.assertFalse(row["content"] or row["summary"])
        self.assertTrue(row["time_parse_error"])
        self.assertEqual(entry(self.cfg)["published_at"], "2026-01-01T00:00:00+00:00")

    def test_persistent_alert_only_for_new_evidence_and_replay_excludes_correction(self):
        cfg = feed("SEC Releases", channel="official", monitor_only=True)
        end = pd.Timestamp("2026-01-01T02:00Z")
        states = db.initialize(self.path)
        first = dict(entry(cfg), title="SEC charges issuer with securities fraud")
        db.record_poll(self.path, [cfg], [db.FeedResult([first])], states, "fast", 1)
        self.assertEqual(db.track_alerts(self.path, end)[0][0], "首次预警")
        self.assertEqual(db.track_alerts(self.path, end), [])
        fixed = dict(entry(cfg, "b"), title="Correction: Company denies securities fraud", url=first["url"],
                     collected_at="2026-01-01T02:01:00+00:00")
        db.record_poll(self.path, [cfg], [db.FeedResult([fixed])], states, "fast", 1)
        later = end + pd.Timedelta(minutes=1)
        self.assertEqual(db.track_alerts(self.path, later)[0][:2], ("更正待核", "P2"))
        self.assertEqual(len(db.alert_history(self.path, end, 24)), 1)
        self.assertEqual(len(db.alert_history(self.path, later, 24)), 2)
