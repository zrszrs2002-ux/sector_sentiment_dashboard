"""Offline release drills. Fixture values are synthetic, not a live macro series."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from threading import Event
from unittest.mock import MagicMock, patch

import pandas as pd

from src import macro_data as macro, monitor_store as db, news_collector as rss, release_watch as watch
from src.monitor import combine, situations, thread_reports


NOW = pd.Timestamp("2026-12-18T15:00Z")
SLOTS = [s for s in watch.schedule() if s["sources"][0] in macro.INDICATORS
         and s["date"].startswith("2026-12")]
CPI = next(s for s in SLOTS if s["sources"][0] == "US CPI")
DUE = pd.Timestamp(CPI["time"])


def bls_points():
    numbers = {"CES0000000001": ["150010", "150000"], "LNS14000000": ["4.2","4.3"],
               "CUSR0000SA0": ["312.3", "312"], "CUUR0000SA0": ["309", "300"],
               "WPSFD4": ["199", "200"], "WPUFD4": ["214", "200"]}
    series = []
    for code, (a, b) in numbers.items():
        prior = code in {"WPUFD4", "CUUR0000SA0"}
        series.append({"seriesID": code, "data": [
            {"year":"2026","period":"M13","value":"8888"},
            {"year":"2025" if prior else "2026","period":"M11" if prior else "M10","value": b},
            {"year":"2026","period":"M11","value": a}]})
    return macro.parse_bls(json.dumps({"status":"REQUEST_SUCCEEDED","Results":{"series":series}}).encode())


def fred_points():
    return macro.parse_fred(b"observation_date,PAYEMS,CPIAUCSL,PPIFIS\n"
                            b"2026-10-01,150000,312.0,200\n2026-11-01,150010,312.300,199.00\n")


class MacroTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(rss, "RAW_ARTICLES_PATH", self.root/"raw.csv"))
        self.path = rss.monitor_path()
        db.initialize(self.path)
        self.cfg = {c.source:c for c in rss.build_feed_configs()}

    def put(self, source, rows):
        configs = [self.cfg[source]]
        states = db.initialize(self.path)
        return db.record_poll(self.path, configs, [db.FeedResult(rows, status=200,received=len(rows))], states,"macro",0)

    def test_indicator_units_exact_month_and_shared_primary_identity(self):
        a = macro.observations(macro.BLS, bls_points(), SLOTS, NOW)
        b = macro.observations(macro.FRED, fred_points(), SLOTS, NOW)
        self.assertEqual(len(a), 3)
        self.assertEqual([r["article_id"] for r in a],[r["article_id"] for r in b])
        facts = {r["macro"]["release"]:r["macro"] for r in a}
        self.assertIn("+10,000 人", facts["US Employment"]["value"])
        self.assertIn("4.2%", facts["US Employment"]["supplement"])
        self.assertIn("+0.1%", facts["US CPI"]["value"])
        self.assertIn("+3.0%", facts["US CPI"]["supplement"])
        self.assertIn("-0.5%", facts["US PPI"]["value"])
        self.assertIn("+7.0%", facts["US PPI"]["supplement"])
        self.assertIn("ppi_12152026.htm",facts["US PPI"]["original"])
        self.assertFalse(any(r["macro"]["supplement"] for r in b))
        self.assertEqual(macro.month_shift("2027-01",-1), "2026-12")

    def test_never_use_wrong_month_annual_average_forecast_or_wrong_series(self):
        p = bls_points()
        self.assertFalse(macro.observations(macro.BLS,p,[CPI],DUE-pd.Timedelta(seconds=1)))
        del p["CUSR0000SA0"]["2026-11"]
        self.assertFalse(macro.observations(macro.BLS,p,[CPI],NOW))
        p = fred_points()
        del p["WPSFD4"]["2026-10"]
        self.assertEqual(len(macro.observations(macro.FRED,p,SLOTS,NOW)), 2)
        with self.assertRaises(ValueError):
            macro.parse_fred(b"observation_date,PPIACO\n2026-11-01,190\n")
        with self.assertRaises(ValueError):
            macro.parse_fred(b"observation_date,PAYEMS\n2026-11-01,42\n2026-11-01,11\n")
        with self.assertRaises(ValueError):
            macro.parse_bls(b'{"status":"REQUEST_NOT_PROCESSED","message":["limit"]}')
        with self.assertRaises(ValueError):
            macro.parse_fred(b"DATE,PPIFIS\n2026-11-01,.\n2026-10-01,NaN\n")
        with self.assertRaises(ValueError):
            macro.parse_fred(b"<html>temporarily unavailable</html>")

    def test_backfill_over_14_days_and_dual_delivery_never_invents_news_or_double_counts(self):
        received = macro.observations(macro.FRED,fred_points(),SLOTS,NOW)
        self.assertEqual(self.put(macro.FRED,received),3)
        self.assertEqual(len(db.track_alerts(self.path, NOW)),3)
        later = NOW + pd.Timedelta(minutes=10)
        direct = macro.observations(macro.BLS,bls_points(),SLOTS,later)
        self.put(macro.BLS,direct)
        self.assertFalse(db.track_alerts(self.path,later))
        self.assertEqual(self.put(macro.BLS,direct),0)
        self.assertEqual(len(db.alert_history(self.path,later,1)),3)
        self.assertFalse(db.pending_records(self.path)[1])
        after = [x for x in watch.check(self.path,later) if x["period"] and x["expected"]<later]
        self.assertEqual(len(after),3)
        for row in after:
            self.assertEqual(row["state"],"权威数据补位")
            self.assertTrue(row["late"])
            self.assertFalse(row["original"])
            self.assertEqual(set(row["channels"]),set(macro.PROVIDERS))
        prior = [x for x in watch.check(self.path,NOW) if x["period"] and x["expected"]<NOW]
        self.assertTrue(all(x["channels"]==[macro.FRED] for x in prior))
        self.assertFalse(db.recent(self.path,NOW-pd.Timedelta(seconds=1)).shape[0])
        frame = combine(pd.DataFrame(),db.recent(self.path,later),later)
        self.assertEqual(len(frame),3)
        events = situations(thread_reports(frame),later,720)
        self.assertTrue(events.support.eq(1).all())
        self.assertTrue(events.priority.eq("P1").all())

    def test_revision_then_reversion_retains_origins_and_flags_conflict(self):
        for provider, values in [(macro.FRED,fred_points()), (macro.BLS,bls_points())]:
            self.put(provider,macro.observations(provider,values,[CPI],NOW))
        db.track_alerts(self.path,NOW)
        changed = bls_points()
        changed["CUSR0000SA0"]["2026-11"] += 1
        later = NOW + pd.Timedelta(minutes=2)
        self.put(macro.BLS,macro.observations(macro.BLS,changed,[CPI],later))
        self.assertEqual(db.track_alerts(self.path,later)[0][1],"P2")
        def status(end):
            return next(x["state"] for x in watch.check(self.path,end) if x["date"] == CPI["date"])
        self.assertEqual(status(later),"数值待核")
        again = later + pd.Timedelta(minutes=1)
        self.put(macro.BLS,macro.observations(macro.BLS,bls_points(),[CPI],again))
        self.assertEqual(status(again),"权威数据补位")
        self.assertEqual(status(later),"数值待核")
        self.assertEqual(len(db.recent(self.path,again)),4)
        self.assertEqual(db.track_alerts(self.path,again)[0][1],"P1")

    def test_original_later_is_not_the_same_thing_as_mirror(self):
        first = DUE + pd.Timedelta(minutes=1)
        self.put(macro.FRED,macro.observations(macro.FRED,fred_points(),[CPI],first))
        db.track_alerts(self.path,first)
        def press(title):
            return rss.entry_to_record(
                {"title":title,"published":DUE.isoformat(),"link":"https://www.bls.gov/news.release/cpi.nr0.htm"},
                self.cfg["US CPI"], (first+pd.Timedelta(minutes=1)).isoformat())
        for title in ("CPI release preview", "CPI for all items rises in October"):
            self.assertFalse(press(title).get("macro_key"))
        doc = press("CPI for all items rises in November")
        self.assertEqual(doc["macro_key"],"US CPI:2026-11")
        self.put("US CPI",[doc])
        later = first+pd.Timedelta(minutes=3)
        self.assertEqual(db.track_alerts(self.path,later)[0][0],"原件补齐")
        slot = next(x for x in watch.check(self.path,later) if x["date"] == CPI["date"])
        self.assertTrue(slot["original"])
        self.assertEqual(slot["state"], "已预警")
        self.assertEqual(slot["detected"],first)

    def test_public_api_budget_survives_restarts_and_limits_manual_calls(self):
        cfg = self.cfg[macro.BLS]
        now = NOW.timestamp()
        for n in range(20):
            self.assertTrue(db.select_due(self.path,[cfg],{},now+61*n,False))
            self.assertFalse(db.select_due(self.path,[cfg],{},now+61*n+1,False))
        self.assertFalse(db.select_due(self.path,[cfg],{},now+5000,False))
        self.assertTrue(db.select_due(self.path,[cfg],{},now+86401,False))
        self.assertEqual(len(macro.api_request(NOW)["seriesid"]),6)

    def test_urgent_post_release_check_overrides_idle_but_not_provider_backoff(self):
        cfg = self.cfg[macro.BLS]
        key = db.feed_key(cfg)
        now = DUE.timestamp()
        with closing(db.connect(self.path)) as conn, conn:
            conn.execute("INSERT INTO capture_clock VALUES(?,?,?)",(key,now-240,now+18000))
        self.assertFalse(db.select_due(self.path,[cfg],{},now-20,True))
        self.assertFalse(db.select_due(self.path,[cfg],{key:{"retry_at":now+600}},now,True))
        self.assertTrue(db.select_due(self.path,[cfg],{},now,True))

    def test_wire_is_not_official_and_early_or_other_country_is_rejected(self):
        stamp = DUE+pd.Timedelta(seconds=15)
        def wire(title):
            return rss.entry_to_record({"title":title,"link":"https://example.org/", "published":stamp.isoformat()},
                                       self.cfg["FXStreet Macro"],stamp.isoformat())
        for title in ("UK CPI 3.2% hits US markets", "US CPI forecast: 3.1%", "US CPI expected to rise 2.2%"):
            self.assertFalse(wire(title)["macro_key"],title)
        item = wire("US CPI rises 0.2% in November")
        self.assertEqual(item["macro_key"],"US CPI:2026-11")
        self.put("FXStreet Macro",[item])
        self.assertEqual(db.track_alerts(self.path,stamp)[0][:2],("首报待核","P2"))
        end = stamp+pd.Timedelta(minutes=13)
        slot = next(x for x in watch.check(self.path,end) if x["date"]==CPI["date"])
        self.assertEqual(slot["state"], "未见原件")
        self.assertEqual(slot["flash"],stamp)
        self.put(macro.BLS,macro.observations(macro.BLS,bls_points(),[CPI],end))
        self.assertEqual(db.track_alerts(self.path,end)[0][:2],("预警升级","P1"))

    def test_200_with_old_series_cannot_appear_as_current_print(self):
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [
            b"observation_date,PAYEMS,CPIAUCSL,PPIFIS\n2026-09-01,123,11,19\n2026-10-01,456,33,66\n"]
        with patch.object(rss.requests,"get",return_value=response), patch.object(watch,"schedule",return_value=SLOTS), \
             patch.object(rss,"datetime") as clock:
            clock.now.return_value=NOW.to_pydatetime()
            result = rss.fetch_feed(self.cfg[macro.FRED])
        self.assertFalse(result.ok)
        self.assertIn("等待本期",result.error)
        self.assertFalse(result.records)

    def test_slow_endpoint_does_not_delay_first_alert(self):
        notified = Event()
        original = db.log_alert_check
        def mark(*args):
            original(*args)
            notified.set()
        def delayed(cfg):
            if cfg.source == macro.FRED and not notified.wait(4):
                return db.FeedResult(error="blocked")
            points = bls_points() if cfg.source == macro.BLS else fred_points()
            rows = macro.observations(cfg.source,points,SLOTS,NOW)
            return db.FeedResult(rows, status=200, received=len(rows))
        current_poll = db.latest_poll
        def fake_poll(path):
            return dict(current_poll(path), finished=NOW.isoformat())
        configs = [self.cfg[macro.FRED], self.cfg[macro.BLS]]
        with patch.object(rss,"fetch_feed",side_effect=delayed), patch.object(db,"log_alert_check",side_effect=mark), \
             patch.object(db,"latest_poll",side_effect=fake_poll), patch.object(rss,"RSS_WORKERS",2):
            results,added,changes=rss.poll_feeds(configs,fast=True,macro_only=True)
        self.assertEqual([r.status for r in results],[200,200])
        self.assertEqual((added,len(changes)),(6,3))
        self.assertFalse(db.pending_records(self.path)[1])

    def test_calendar_includes_gdp_and_pce_with_distinct_patterns(self):
        slots = [s for s in watch.schedule() if s["date"]=="2026-12-23"]
        self.assertEqual(len(slots), 2)
        now = pd.Timestamp("2026-12-23T13:32:00Z")
        gdp = {"title":"GDP (Third Estimate), Industries, Corporate Profits", "article_id":"one",
               "source":"BEA Releases", "published_at":now.isoformat(), "collected_at":now.isoformat()}
        status = watch.reconcile(slots,[gdp],[],now)
        self.assertEqual({r["label"] for r in status if r["original"]},{"美国 GDP 估算"})
        self.assertIn("BEA Releases",watch.hot_sources(now))

    def test_wire_can_never_produce_a_p1_by_repetition_alone(self):
        at=DUE+pd.Timedelta(seconds=12)
        for name,title in [("FXStreet Macro","US CPI rose 0.3%"),("InvestingLive Macro","US CPI up 0.3% on month")]:
            row=rss.entry_to_record(dict(title=title,published=at.isoformat(),link="https://news.example/"+title[-1]),
                                    self.cfg[name],at.isoformat())
            self.put(name,[row])
        alerts=db.track_alerts(self.path,at,macro_only=True)
        self.assertEqual(len(alerts),1)
        self.assertEqual(alerts[0][1],"P2")
        self.assertFalse(db.track_alerts(self.path,at))
