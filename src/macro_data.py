"""Free, structured US macro evidence. Observation month is NOT a release timestamp.

The BLS API and FRED are separate delivery paths for the same BLS statistics.
Do not treat either as a copy of the news release or as an independent publisher.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import io
import json
import re
from zoneinfo import ZoneInfo


BLS = "BLS Public Data"
FRED = "St. Louis Fed FRED"
PROVIDERS = (BLS, FRED)
RAPID_MEDIA = {"FXStreet Macro", "InvestingLive Macro", "Investing.com Indicators", "CNBC Economy RSS"}
NEW_YORK = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class Indicator:
    series: str
    fred: str
    extra: str
    slug: str


INDICATORS = {
    "US Employment": Indicator("CES0000000001", "PAYEMS", "LNS14000000", "empsit"),
    "US CPI": Indicator("CUSR0000SA0", "CPIAUCSL", "CUUR0000SA0", "cpi"),
    "US PPI": Indicator("WPSFD4", "PPIFIS", "WPUFD4", "ppi"),
}
SERIES = {s for spec in INDICATORS.values() for s in (spec.series, spec.extra)}
FRED_CODES = {spec.fred: spec.series for spec in INDICATORS.values()}


def month_shift(period, months):
    year, month = map(int, period.split("-"))
    y, m = divmod(year * 12 + month - 1 + months, 12)
    return f"{y:04d}-{m+1:02d}"


def period_of(slot):
    # These three monthly series normally report the previous month's data.
    # An explicitly postponed release can override that convention in the calendar.
    return slot.get("period") or month_shift(slot["date"][:7], -1)


def slot_key(slot):
    return f"{slot['sources'][0]}:{period_of(slot)}"


def official_url(slot):
    spec = INDICATORS[slot["sources"][0]]
    return f"https://www.bls.gov/news.release/archives/{spec.slug}_{slot['time']:%m%d%Y}.htm"


def api_request(now):
    year = now.astimezone(NEW_YORK).year
    return dict(seriesid=sorted(SERIES), startyear=str(year-2), endyear=str(year))


def _number(raw):
    text = str(raw).strip()
    if not re.fullmatch(r"\d{1,10}(?:\.\d{1,8})?", text):
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _put(points, code, period, raw):
    value = _number(raw)
    if value is None or (code == "LNS14000000" and value > 100) or (code != "LNS14000000" and value <= 0):
        return
    series = points.setdefault(code, {})
    if period in series and series[period] != value:
        raise ValueError("ambiguous monthly observation")
    series[period] = value


def parse_bls(body):
    document = json.loads(body)
    if document.get("status") != "REQUEST_SUCCEEDED":
        raise ValueError("BLS request was not successful")
    points = {}
    for series in document["Results"]["series"]:
        code = series["seriesID"]
        if code not in SERIES:
            continue
        for row in series["data"]:
            if (re.fullmatch(r"\d{4}", str(row.get("year", ""))) and
                    re.fullmatch(r"M(?:0[1-9]|1[0-2])", str(row.get("period", "")))):
                _put(points, code, f"{row['year']}-{row['period'][1:]}", row.get("value"))
    if not points:
        raise ValueError("no valid monthly BLS observations")
    return points


def parse_fred(body):
    reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig"), newline=""))
    fields = reader.fieldnames or []
    if not fields or fields[0] not in {"observation_date", "DATE"} or len(set(fields)) != len(fields):
        raise ValueError("invalid FRED CSV")
    points = {}
    for row in reader:
        date = row[fields[0]]
        if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])-01", date or ""):
            continue
        for name, code in FRED_CODES.items():
            _put(points, code, date[:7], row.get(name))
    if not points:
        raise ValueError("no matching FRED series")
    return points


def _pct(current, baseline):
    value = ((current / baseline - 1) * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return "0.0%" if not value else f"{value:+.1f}%"


def _plain(value):
    return format(value.normalize(), "f")


def _readout(source, points, period):
    spec = INDICATORS[source]
    series = points.get(spec.series, {})
    current = series.get(period)
    previous = series.get(month_shift(period, -1))
    if current is None or previous is None:
        return None
    extra = points.get(spec.extra, {})
    supplement = ""
    if source == "US Employment":
        headline = f"非农就业季调月变动 {(current-previous)*1000:+,.0f} 人"
        if period in extra:
            supplement = f"季调失业率 {extra[period]:.1f}%"
    else:
        headline = ("CPI-U" if source == "US CPI" else "最终需求 PPI") + " 季调环比 " + _pct(current, previous)
        year_ago = month_shift(period, -12)
        if period in extra and year_ago in extra:
            supplement = "未季调同比 " + _pct(extra[period], extra[year_ago])
    return dict(level=_plain(current), previous=_plain(previous), value=headline, supplement=supplement)


def observations(provider, points, slots, now):
    """Never use latest-row position or the retrieval day to infer a release."""
    records = []
    for slot in slots:
        source = slot["sources"][0]
        if source not in INDICATORS or not now-timedelta(days=30) < slot["time"] <= now:
            continue
        period = period_of(slot)
        facts = _readout(source, points, period)
        if facts is None:
            continue
        spec = INDICATORS[source]
        series = spec.series if provider == BLS else spec.fred
        url = ("https://data.bls.gov/timeseries/" if provider == BLS else "https://fred.stlouisfed.org/series/") + series
        facts.update(slot=slot_key(slot), period=period, series=series, provider=provider,
                     original=official_url(slot), release=source)
        stamp = slot["time"].astimezone(UTC).isoformat(timespec="seconds")
        # Primary level pair is the basis for cross-channel identity, not rounded percentages.
        basis = "|".join([facts["slot"], facts["level"], facts["previous"]])
        item_id = "macro-" + sha256(basis.encode()).hexdigest()[:20]
        unit = "千人" if source == "US Employment" else "指数点"
        summary = "；".join(s for s in (
            facts["supplement"], f"季调序列 {series}（{unit}）：{facts['previous']} → {facts['level']}",
            "按最新可见序列计算，可能含修订；日程时间并非渠道到达时间。") if s)
        records.append(dict(article_id=item_id, source=provider, publisher="BLS", channel="official",
                            title=f"{slot['label']} · {period} · {facts['value']}", summary=summary, url=url,
                            published_at=stamp, collected_at=now.astimezone(UTC).isoformat(timespec="seconds"),
                            language="zh", time_parse_error="precision: scheduled release",
                            macro_key=facts["slot"], macro=facts))
    return records


def matches_slot(row, slot, end):
    """A series receipt is valid only for this source, month and edition of the calendar."""
    data = row.get("macro")
    if not isinstance(data, dict) or row.get("source") not in PROVIDERS:
        return False
    spec = INDICATORS.get(slot["sources"][0])
    if not spec or slot["time"] > end:
        return False
    expected = spec.series if row["source"] == BLS else spec.fred
    return (data.get("provider") == row["source"] and data.get("series") == expected
            and data.get("slot") == slot_key(slot) and data.get("period") == period_of(slot)
            and all((_number(data.get(k)) or 0) > 0 for k in ("level", "previous")))


def primary_match(row, slot, end):
    """A BLS press item is distinct from a database receipt, preview or prior period."""
    if row["source"] != slot["sources"][0] or row["source"] not in INDICATORS:
        return False
    stamp = datetime.fromisoformat(row["published_at"])
    observed = datetime.fromisoformat(row["collected_at"])
    if (row.get("time_parse_error") or not slot["time"] <= observed <= end or stamp > end
            or stamp.astimezone(NEW_YORK).date() != slot["time"].date()):
        return False
    title = row["title"]
    if not slot["pattern"].search(title) or re.search(r"\b(?:preview|upcoming|scheduled|forecast)\b", title, re.I):
        return False
    named = re.search(r"\b(january|february|march|april|may|june|july|august|september|october|november|december)"
                      r"(?:\s+(20\d\d))?\b", title, re.I)
    if named:
        month = ("january february march april may june july august september october november december"
                 .split().index(named[1].lower()) + 1)
        expected = period_of(slot)
        if month != int(expected[-2:]) or (named[2] and named[2] != expected[:4]):
            return False
    return True


_WIRE = {
    "US Employment": r"non[- ]?farm payrolls?|NFP|非农就业|非農就業",
    "US CPI": r"\bCPI\b|consumer price index|消费者价格指数",
    "US PPI": r"\bPPI\b|producer price index|生产者价格指数",
}
_FORWARD = re.compile(
    r"\b(?:preview|forecast|ahead of|due|could|predicted|expected to|will|estimates? for|"
    r"consensus for|seen at|projection|ADP|initial claims|revised from)\b|前瞻|预计|预测|即将|[?？]", re.I)


def wire_slot(row, slots):
    """A timely, explicit US print can raise a lead but cannot fill an official gap."""
    if row.get("source") not in RAPID_MEDIA or row.get("time_parse_error"):
        return ""
    title = row["title"]
    if _FORWARD.search(title):
        return ""
    country = re.search(r"\b(?:U\.?S\.?|United States)(?![a-z])|美国|美國", title, re.I)
    if not country:
        return ""
    found = [(code, m) for code, pattern in _WIRE.items()
             if (m := re.search(pattern, title[country.end():], re.I)) and m.start() < 45]
    if len(found) != 1:
        return ""
    code, match = found[0]
    rest = title[country.end()+match.end():]
    actual = (r"\d[\d,.]*\s*(?:k\b|thousand|万人|萬人)|\d{1,3},\d{3}\b"
              if code == "US Employment" else r"\d+(?:\.\d+)?\s*[%％]")
    if not re.search(actual, rest[:55], re.I):
        return ""
    stamp = datetime.fromisoformat(row["published_at"])
    observed = datetime.fromisoformat(row["collected_at"])
    if stamp > observed:
        return ""
    for slot in slots:
        if slot["sources"][0] == code and timedelta() <= stamp-slot["time"] <= timedelta(minutes=90):
            return slot_key(slot)
    return ""
