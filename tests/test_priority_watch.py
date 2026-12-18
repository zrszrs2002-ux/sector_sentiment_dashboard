"""Controlled, offline drills for timeliness, outages and missing major events."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from src import monitor_store as db, news_collector as rss, release_watch
from src.finance_scope import relevant
from src.live_watch import LiveWatch, desktop_watch
from src.monitor import combine, situations, thread_reports
from src.priority_feeds import disclosure_entries, halt_entries, release_list


END = pd.Timestamp("2026-12-18T14:00:00Z")


def config(name="desk", priority=False, official=False, adapter="rss"):
    return rss.FeedConfig(name, f"https://example.org/{name}", 1, 100, False,
                          channel="official" if official else "media", adapter=adapter,
                          interval_seconds=90 if priority else 900, monitor_only=True)


def article(cfg, key, title, *, published=END, observed=END):
    row = rss.entry_to_record(dict(title=title, link="https://example.org/"+key, published=published.isoformat()),
                              cfg, observed.isoformat())
    row["article_id"] = key
    row["channel"] = cfg.channel
    return row


class PriorityWatchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(rss, "RAW_ARTICLES_PATH", root/"raw.csv"))
        self.path = rss.monitor_path()
        self.states = db.initialize(self.path)

    def insert(self, cfg, *items):
        resp = db.FeedResult(list(items), status=200, received=len(items))
        db.record_poll(self.path, [cfg], [resp], self.states, "fast", 0.1)
        self.states = db.initialize(self.path)

    def test_priority_committed_and_alerted_before_slow_feed_is_polled(self):
        slow = config("slow")
        fast = config("ECB News", True, True)
        def fetch(cfg):
            if cfg.source == slow.source:
                with closing(db.connect(self.path)) as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 1)
                return [], "timeout"
            now = pd.Timestamp.now(tz="UTC").floor("s")
            return [article(cfg, "ecb", "Monetary policy decisions", published=now, observed=now)], None
        with patch.object(rss, "fetch_feed", side_effect=fetch):
            results, added, changes = rss.poll_feeds([slow, fast], fast=True)
        self.assertEqual([r.ok for r in results], [False, True])
        self.assertEqual((added,changes[0][1]), (1, "P1"))
        poll, health = db.health(self.path,pd.Timestamp.now(tz="UTC"))
        self.assertEqual((poll["alerts"], len(health)), ("ok", 2))
        self.assertEqual(poll["previous"], "")

    def test_single_report_escalation_and_duplicate_suppression(self):
        a, b = config("one"), config("two")
        self.insert(a, article(a, "a", "Acme files for Chapter 11 bankruptcy"))
        self.assertEqual(db.track_alerts(self.path, END)[0][:2], ("首报待核", "P2"))
        self.assertFalse(db.track_alerts(self.path, END))
        next_minute = END + pd.Timedelta(minutes=1)
        self.insert(b, article(b, "b", "Acme files for bankruptcy after losing contract", observed=next_minute))
        self.assertFalse(db.track_alerts(self.path, END))
        self.assertEqual(db.track_alerts(self.path, next_minute)[0][:2], ("预警升级", "P1"))
        self.assertFalse(db.track_alerts(self.path, next_minute))
        self.assertEqual(len(db.alert_history(self.path, next_minute, 1)), 2)

    def test_late_official_notice_is_not_discarded_or_presented_as_breaking(self):
        c = config("Fed Releases", official=True)
        self.insert(c,article(c,"fed","Federal Reserve issues FOMC statement",published=END-pd.Timedelta(days=8)),
                    article(c,"old","Federal Reserve issues FOMC statement",published=END-pd.Timedelta(days=20)))
        self.assertEqual(db.track_alerts(self.path, END)[0][:2], ("迟到补报","P1"))
        self.assertFalse(db.track_alerts(self.path, END))
        self.assertEqual(db.alert_history(self.path,END,1)[0]["thread"], "fed")
        self.assertFalse(db.alert_history(self.path, END-pd.Timedelta(seconds=1),1))

    def test_qualifying_media_cannot_mask_a_late_official_document(self):
        c = config("ECB News", official=True)
        early = END-pd.Timedelta(hours=24,minutes=20)
        self.insert(c, article(c,"orig","Monetary policy decisions",published=early))
        other = config("other")
        self.insert(other, article(other,"rewrite","ECB raises rates by a quarter point",
                                   published=early+pd.Timedelta(hours=1)))
        self.assertEqual({t[0] for t in db.track_alerts(self.path, END)}, {"首报待核","迟到补报"})
        self.assertFalse(db.track_alerts(self.path, END))
        self.assertIn("orig", db.alert_history(self.path, END, 1)[0]["evidence"])

    def test_macro_anchors_and_precise_finance_admission(self):
        cases = ["央行宣布下调存款准备金率0.5个百分点", "公司未按期足额兑付本息",
                 "Business cuts full-year guidance", "Micron plans $25 billion expansion at new site",
                 "European Central Bank raises rates", "Market-wide circuit breaker triggered",
                 "证监会严肃查处上市公司财务造假案件", "SEC charges two traders", "BOJ raises interest rates"]
        for i, title in enumerate(cases):
            cfg = config("official", official=True)
            record = article(cfg, str(i), title)
            self.assertTrue(relevant(record), title)
            groups = thread_reports(combine(pd.DataFrame(), pd.DataFrame([record]), END))
            self.assertEqual(situations(groups, END, 24).iloc[0].priority,"P1",title)
        self.assertFalse(relevant(dict(title="A robot wins a university science fair")))
        for i, title in enumerate(["Rumor: Fed cuts rates", "央行否认降息传闻", "Analysts expect the Fed may cut rates",
                                   "ECB raises rates? A preview", "World Bank launches research paper"]):
            cfg = config("official", official=True)
            self.insert(cfg,article(cfg,f"rumor{i}",title))
        self.assertEqual(db.track_alerts(self.path, END), [])

    def test_exchange_clock_dst_symbol_isolation_and_resume(self):
        def halt(symbol, day, clock="09:31:00.120", resume=""):
            return dict(ndaq_issuesymbol=symbol, ndaq_haltdate=day, ndaq_halttime=clock,
                        ndaq_resumptiontradetime=resume, ndaq_reasoncode="T1")
        rows, bad = halt_entries([halt("A","12/18/2026"),halt("B","12/18/2026"),
                                  halt("A","12/18/2026",resume="10:30:00"), halt("A","07/06/2026"), {}])
        self.assertEqual(bad,1)
        self.assertTrue(rows[0]["published"].endswith("-05:00"))
        self.assertTrue(rows[3]["published"].endswith("-04:00"))
        cfg = config("Nasdaq Trade Halts", True, True, "halt")
        at = END+pd.Timedelta(hours=1)
        records = [rss.entry_to_record(r,cfg,at.isoformat()) for r in rows]
        self.assertEqual(records[0]["published_at"], "2026-12-18T14:31:00+00:00")
        self.insert(cfg,*records[:2])
        self.assertEqual(len(db.track_alerts(self.path,at)),2)
        self.insert(cfg,records[2])
        updates = db.track_alerts(self.path,at)
        self.assertEqual([(a,b) for a,b,_ in updates],[("复牌安排","P3")])

    def test_release_list_is_date_only_deduplicated_and_origin_bound(self):
        body = """<ul><li><a title="工业生产者出厂价格" href="./202612/t20261218_11.html">PPI</a>
             <a title="PPI" href="./202612/t20261218_11.html">again</a><span>2026-12-18</span></li>
             <li><a href="https://other.invalid/sj/zxfb/202612/t20261218_99.html" title="untrusted"></a>
             <span>2026-12-18</span></li></ul>"""
        rows, bad = release_list(body.encode(),"https://www.stats.gov.cn/sj/zxfb/","stats",END)
        self.assertEqual((len(rows),bad),(1,0))
        self.assertEqual(rows[0]["precision"], "precision: date only")
        self.assertEqual(rows[0]["published"], "2026-12-18T00:00:00+08:00")
        rows, _ = release_list(b'<li><span class="time">12-31</span><a href="/csrc/c100028/c42/content.shtml">x</a></li>',
                              "https://www.csrc.gov.cn/csrc/xwfb/","csrc",pd.Timestamp("2027-01-01T03:00Z"))
        self.assertTrue(rows[0]["published"].startswith("2026-12-31"))

    def test_cadence_and_remote_cooldown_even_during_release(self):
        halt = config("Nasdaq Trade Halts", True, True, "halt")
        self.assertEqual(db.select_due(self.path,[halt],{},10,False),[halt])
        self.assertFalse(db.select_due(self.path,[halt],{},69,False))
        self.assertEqual(db.select_due(self.path,[halt],{},70,False),[halt])
        c = config("US CPI", official=True)
        now = datetime(2027,1,13,13,30,tzinfo=timezone.utc).timestamp()
        key = db.feed_key(c)
        with closing(db.connect(self.path)) as conn, conn:
            conn.execute("INSERT INTO capture_clock VALUES(?,?,?)",(key,now-80,now+800))
        self.assertTrue(db.select_due(self.path,[c],{},now,True))
        self.assertFalse(db.select_due(self.path,[c],{key:{"retry_at":now+120}},now,True))

    def test_healthy_http_can_be_stale_and_rollover_is_not_counted_as_loss(self):
        c = config()
        now = pd.Timestamp.now(tz="UTC")
        self.insert(c,article(c,"stale","Market prices",published=now-pd.Timedelta(days=45)))
        route = db.coverage(self.path,pd.Timestamp.now(tz="UTC"),[c]).iloc[0]
        self.assertTrue(route.ok)
        self.assertEqual(route.state,"内容滞后")
        self.insert(c,*(article(c,str(i),"Market prices",published=now-pd.Timedelta(hours=i+1)) for i in range(6)))
        self.assertEqual(db.coverage(self.path,pd.Timestamp.now(tz="UTC"),[c]).iloc[0].state,"可能滚出")

    def test_expected_release_finds_missing_document_and_unlogged_alert(self):
        c = config("US CPI", official=True)
        slots = [s for s in release_watch.schedule() if s["label"]=="美国 CPI" and s["date"]=="2026-12-10"]
        expected = pd.Timestamp("2026-12-10T13:30Z")
        self.assertEqual(slots[0]["time"],expected)
        self.assertTrue("US CPI" in release_watch.hot_sources(pd.Timestamp("2027-07-14T12:32Z")))
        row = article(c,"cpi","CPI for all items decreases",published=expected,observed=expected+pd.Timedelta(minutes=22))
        def state(end,rows,alerts=()):
            return release_watch.reconcile(slots,rows,alerts,end)[0]["state"]
        self.assertEqual(state(expected, [row]), "等待原件")
        self.assertEqual(state(expected+pd.Timedelta(minutes=15), [row]), "未见原件")
        self.assertEqual(state(END,[dict(row,source="News media")]),"未见原件")
        self.assertEqual(state(END,[row]),"已收未预警")
        self.assertEqual(state(END,[row],[dict(detected=END.isoformat(),evidence='["cpi"]')]),"迟报")

    def test_desktop_watch_starts_only_on_request_stops_cleanly(self):
        ran = Event()
        def scan(**kwargs):
            ran.set()
            return {"feeds":0}
        with patch("src.live_watch.fast_scan", side_effect=scan) as capture:
            watch = LiveWatch()
            capture.assert_not_called()
            watch.start()
            watch.start()
            self.assertTrue(ran.wait(2))
            self.assertIs(desktop_watch(),watch)
            desktop_watch().stop()
            watch.worker.join(2)
            self.assertFalse(watch.running())
            self.assertIsNot(desktop_watch(),watch)
            capture.assert_called_once_with(scheduled=True)

    def test_disclosure_paging_uses_actual_pages_and_reports_shortfall(self):
        def page(n):
            return {"secCode": "600001", "secName": "示例集团", "announcementTitle": "股票停牌的公告",
                    "adjunctUrl": f"finalpage/2026-12-18/{n}.PDF", "announcementTime": int(END.timestamp()*1000)}
        def read(params):
            self.assertEqual(params["pageSize"],"30")
            self.assertEqual(params["seDate"],"2026-12-16~2026-12-18")
            n = int(params["pageNum"])
            return dict(totalAnnouncement=3, totalpages=1, hasMore=n==1,
                        announcements=[page(1),page(2)] if n==1 else [page(2),page(3)])
        rows, invalid, missing, error = disclosure_entries("cninfo",END,90,read)
        self.assertEqual((len(rows),invalid,missing,error),(3,0,0,""))
        self.assertTrue(rows[2]["link"].endswith("/3.PDF"))
        bad = lambda params: read({"seDate":params["seDate"],"pageSize":"30","pageNum":"1"})
        rows, _, missing, error = disclosure_entries("cninfo", END, 90, bad)
        self.assertEqual((len(rows),missing,error),(2,1,"repeated page"))
        def interrupted(params):
            if params["pageNum"]=="2":
                raise TimeoutError
            return read(params)
        rows, _, missing, error = disclosure_entries("cninfo", END, 90, interrupted)
        self.assertEqual((len(rows),missing,error),(2,1,"TimeoutError"))

        def shifted(params):
            if params["seDate"]=="2026-12-18~2026-12-18":
                return dict(totalAnnouncement=3,hasMore=False,announcements=[page(1),page(2),page(3)])
            return dict(totalAnnouncement=3,hasMore=False,announcements=[page(1),page(2),page(2)])
        rows, _, missing, error = disclosure_entries("cninfo", END, 90, shifted)
        self.assertEqual((len(rows),missing,error),(3,0,""))

    def test_pending_alert_recovery_after_write_failure(self):
        cfg = config("ECB News",True,True)
        now = pd.Timestamp.now(tz="UTC").floor("s")
        entry = article(cfg,"ecb","Monetary policy decisions",published=now,observed=now)
        with patch.object(rss,"fetch_feed",return_value=([entry],None)):
            with patch.object(db,"track_alerts",side_effect=OSError("disk full")):
                _,count,changes = rss.poll_feeds([cfg],fast=True)
                self.assertEqual(count,1)
                self.assertIsNone(changes)
                self.assertEqual(db.health(self.path,pd.Timestamp.now(tz="UTC"))[0]["alerts"], "failed")
            _,count,changes = rss.poll_feeds([cfg],fast=True)
        self.assertEqual((count,len(changes)),(0,1))

    def test_same_policy_day_combines_rewrites_not_different_banks(self):
        a,b,c = config("wire"),config("BOJ Releases",True,True),config("ECB News",True,True)
        reports = [article(a,"a","BOJ raises rates by 25 basis points"),
                   article(b,"b","Change in the Guideline for Money Market Operations"),
                   article(c,"c","Monetary policy decisions")]
        groups = thread_reports(combine(pd.DataFrame(),pd.DataFrame(reports),END))
        self.assertEqual(sorted(map(len, groups.values())),[1,2])
        self.assertEqual({r["article_id"] for g in groups.values() if len(g)==2 for r in g},{"a","b"})

    def test_same_headline_material_update_and_correction_reopen_without_double_count(self):
        cfg = config("wire")
        row = article(cfg,"one","Issuer releases earnings",published=END)
        self.insert(cfg,row)
        self.assertFalse(db.track_alerts(self.path, END))
        for minute, summary, kind in [(1,"Company cuts full-year guidance","首报待核"),
                                      (2,"Correction: Company denies changing its guidance","更正待核")]:
            when = END + pd.Timedelta(minutes=minute)
            revised = dict(row,summary=summary,collected_at=when.isoformat())
            self.insert(cfg,revised)
            self.assertEqual(db.track_alerts(self.path,when)[0][0],kind)
            self.insert(cfg,revised)
            self.assertFalse(db.track_alerts(self.path,when))
        alerts = db.alert_history(self.path,when,1)
        self.assertEqual(len(alerts),2)
        self.assertEqual(alerts[0]["support"],1)
        self.assertEqual(len(db.recent(self.path,END)),1)
        self.assertEqual(len(db.recent(self.path,when)),3)

    def test_official_protocol_change_is_not_a_second_sighting(self):
        cfg = config("BOJ Releases", True, True)
        first = article(cfg, "first", "Change in the Guideline for Money Market Operations")
        first["url"] = "http://www.boj.or.jp/doc.pdf"
        self.insert(cfg, first)
        self.assertEqual(len(db.track_alerts(self.path, END)), 1)
        later = END + pd.Timedelta(minutes=6)
        self.insert(cfg,dict(first,url="https://www.boj.or.jp/doc.pdf",article_id="second",collected_at=later.isoformat()))
        self.assertFalse(db.track_alerts(self.path, later))
        self.assertEqual(db.recent(self.path,later).article_id.tolist(),["first"])
