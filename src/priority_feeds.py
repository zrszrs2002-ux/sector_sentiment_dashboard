"""Public release lists and exchange notices that are not ordinary RSS entries."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup


CHINA = timezone(timedelta(hours=8))
DISCLOSURES = {
    "cninfo": {"category": "category_fxts_szsh;category_yjyg_szsh;category_yjkb_szsh;"
                           "category_bcgz_szsh;category_zdzc_szsh;category_sszc_szsh;"},
    "cninfo_halt": {"searchkey": "停牌"},
    "cninfo_probe": {"searchkey": "立案"},
}


def disclosure_entries(adapter, now, limit, page_reader, *, repair=True):
    """CNINFO public list. The service returns 30 per page; totalpages can round down.

    A partial batch is retained and explicitly marked. Restarting from the
    newest page on every check covers items shifted by concurrent publications.
    """
    today = now.astimezone(CHINA).date()
    params = {"column": "szse", "tabName": "fulltext", "sortName": "time", "sortType": "desc",
              "pageSize": "30", "seDate": f"{today-timedelta(days=2)}~{today}", **DISCLOSURES[adapter]}
    entries, seen, invalid, total = [], set(), 0, 0
    repeats = set()
    problem = ""
    for page in range(1, (limit+29)//30 + 1):
        try:
            payload = page_reader(dict(params, pageNum=str(page)))
            total = max(total, int(payload["totalAnnouncement"]))
            items = payload["announcements"] or []
            if not isinstance(items, list) or total < 0:
                raise ValueError("bad announcement list")
        except Exception as exc:
            if not entries:
                raise
            problem = type(exc).__name__
            break
        before = len(seen)
        for item in items:
            try:
                code, name = str(item["secCode"]), item["secName"].strip()
                date = datetime.fromtimestamp(int(item["announcementTime"])/1000, CHINA)
                link = item["adjunctUrl"].lstrip("/")
                if not (re.fullmatch(r"\d{6}", code) and name and
                        re.fullmatch(r"finalpage/\d{4}-\d\d-\d\d/\d+\.PDF", link, re.I)):
                    raise ValueError("invalid disclosure")
                if link in seen:
                    repeats.add(date.date())
                    continue
                title = item["announcementTitle"].strip()
                if not title:
                    raise ValueError("empty disclosure")
                entries.append({"title": f"{name} ({code}) · {title}", "symbol": code,
                                "link": "https://static.cninfo.com.cn/" + link,
                                "published": date.isoformat(),
                                "precision": "precision: date only" if date.time() == datetime.min.time() else ""})
                seen.add(link)
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
                invalid += 1
        if not payload.get("hasMore") or len(seen) >= total:
            break
        if before == len(seen):
            problem = "repeated page"
            break
    # Page offsets can shift while a list is being read. Retry only a
    # duplicated date, not the whole exchange, and keep any unresolved deficit visible.
    if repair and not problem and repeats and len(entries) + invalid < total:
        for day in sorted(repeats, reverse=True)[:2]:
            if len(entries) >= min(total, limit):
                break
            def narrower(form, date=day):
                return page_reader(dict(form, seDate=f"{date}~{date}"))
            try:
                extra, _, _, _ = disclosure_entries(adapter, now, 60, narrower, repair=False)
                for row in extra:
                    link = urlsplit(row["link"]).path.lstrip("/")
                    if link not in seen and len(entries) < limit:
                        seen.add(link)
                        entries.append(row)
            except Exception as exc:
                problem = type(exc).__name__
                break
    return entries, invalid, max(total - len(entries) - invalid, 0), problem


LISTS = {
    "pbc": ("a[istitle][href]", "tr", "span.hui12", r"^/(?:goutongjiaoliu|zhengcehuobisi)/"),
    "stats": ("li a[title][href]", "li", "span", r"^/sj/zxfb/\d+/t\d+_\d+\.html$"),
    "csrc": ('li a[href*="/c100028/"]', "li", "span.time", r"^/csrc/c100028/c\d+/content\.shtml$"),
    "stcn": ('li a.ellipsis-2[href^="/article/detail/"]', "li", "span", r"^/article/detail/\d+\.html$"),
}


def _listed_time(raw, now):
    """Never turn a day-only listing into a measured midnight publication."""
    local = now.astimezone(CHINA)
    if re.fullmatch(r"\d\d:\d\d", raw):
        stamp = datetime.combine(local.date(), datetime.strptime(raw, "%H:%M").time(), CHINA)
        if stamp > local + timedelta(minutes=2):
            stamp -= timedelta(days=1)
        return stamp, "precision: inferred date from list clock"
    if re.fullmatch(r"\d\d-\d\d", raw):
        year = local.year - int(raw > local.strftime("%m-%d"))
        raw = f"{year}-{raw}"
    return datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=CHINA), "precision: date only"


def release_list(body, base, adapter, now):
    """Only public list metadata; no follow-up downloads or fabricated timestamps."""
    selector, container, date_selector, allowed = LISTS[adapter]
    soup = BeautifulSoup(body.decode("utf-8", errors="replace"), "html.parser")
    seen, rows, invalid = set(), [], 0
    for a in soup.select(selector):
        url = urljoin(base, a["href"])
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.netloc != urlsplit(base).netloc
                    or not re.match(allowed, parsed.path) or url in seen):
                continue
            title = a.get("title") or a.get_text(" ", strip=True)
            date = a.find_parent(container).select_one(date_selector).get_text(strip=True)
            stamp, error = _listed_time(date, now)
        except (ValueError, AttributeError, TypeError):
            invalid += 1
            continue
        seen.add(url)
        rows.append({"title": title, "link": url, "published": stamp.isoformat(), "precision": error})
    return rows, invalid


def halt_entries(entries):
    """Use Nasdaq's ET halt date and time, not RSS pubDate (often local midnight).

    A resumption schedule is a new version of the same halt, not proof of a trade.
    The original halt timestamp remains the event clock for both versions.
    """
    eastern = ZoneInfo("America/New_York")
    rows, invalid = [], 0
    for entry in entries:
        try:
            symbol = entry["ndaq_issuesymbol"].strip()
            date = entry["ndaq_haltdate"].strip()
            clock = entry["ndaq_halttime"].strip()
            if not symbol or not clock:
                raise ValueError("incomplete halt")
            day = datetime.strptime(date, "%m/%d/%Y").date()
            stamp = datetime.combine(day, datetime.fromisoformat(f"2000-01-01T{clock}").time(), eastern)
            reason = entry.get("ndaq_reasoncode", "")
            title = f"Trading halt: {symbol} · {day} {clock} ET"
            resume = entry.get("ndaq_resumptiontradetime", "").strip()
            if resume:
                title += f" · Resumption scheduled {entry.get('ndaq_resumptiondate') or date} {resume} ET"
            elif reason:
                title += f" · {reason}"
            rows.append({"title": title, "published": stamp.isoformat(), "symbol": symbol,
                         "summary": f"{entry.get('ndaq_issuename', '')} · {entry.get('ndaq_market', '')} · {reason}",
                         "link": "https://www.nasdaqtrader.com/Trader.aspx?id=TradeHalts"})
        except (KeyError, ValueError, TypeError, AttributeError):
            invalid += 1
    return rows, invalid
