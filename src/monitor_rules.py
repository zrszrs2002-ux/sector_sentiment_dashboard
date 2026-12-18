"""Explainable bilingual headline cues. A match is not a verified occurrence."""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from urllib.parse import urlsplit

from src.event_clustering import CONTENT_STOPWORDS
from src.finance_scope import financial_hits
from src.mapping import load_company_mapping
from src.rss_sources import load_rss_sources, split_multi_value

PHASES = {
    "否认/更正": r"den(?:y|ies|ied)|refutes?|correction|debunked|false claims?|no evidence|rules? out|not recalling|no recall|辟谣|闢謠|澄清|否认|否認|不实|不實|更正|未发生|未发生过|无需召回",
    "传闻/待核": r"alleg(?:edly|ations?|ed)|reportedly|rumou?rs?|unconfirmed|may face|could face|risks? of|preparedness|据传|网传|疑似|被曝|涉嫌|据悉|未证实|爆料|流言",
    "处置/结果": r"settles?|settlement|resolved|restored|lifted|approved|sentenced|dismissed|reopens?|终止|结案|处罚|判决|整改|和解|恢复|恢復|复产|罰款",
    "回应/行动": r"confirms?|responds?|apologizes?|announces?|issues recall|回应|回應|承认|证实|道歉|宣布|通报|公告",
    "调查/追问": r"probes?|investigat(?:es?|ion|ing)|inquiry|立案|调查|調查|问询",
}
PLACES = {
    "中国大陆": r"china|chinese|beijing|shanghai|中国(?!香港|台湾|澳门)|中國(?!香港|台灣|澳門)|北京|上海|深圳|广州|内地|大陆",
    "港澳": r"hong kong|macao|澳门|香港|港股",
    "台湾": r"taiwan|taipei|台湾|台灣|臺灣|台北|台股",
    "美国": r"(?-i:US|USA)|u\.s\.?a?|united states|american|washington|new york|美国|美國|美股|纽约|加州|华盛顿",
    "英国": r"u\.?k\.?|british|britain|england|london|英国|英國|伦敦",
    "欧洲": r"europe(?:an)?|eurozone|eu|german(?:y)?|france|french|italy|euro area|欧洲|歐洲|欧盟|歐盟|德国|法国",
    "日本": r"japan(?:ese)?|tokyo|日本|东京|東京",
    "韩国": r"(?:south )?korea(?:n)?|seoul|韩国|韓國",
    "南亚及东南亚": r"india(?:n)?|singapore|malaysia|vietnam|indonesia|thailand|印度|越南|新加坡|马来西亚|泰国",
    "中东": r"middle east|israel(?:i)?|iran(?:ian)?|gaza|saudi|hormuz|中东|中東|伊朗|以色列|加沙",
    "俄乌": r"russia(?:n)?|ukrain(?:e|ian)|moscow|kyiv|俄罗斯|乌克兰|俄乌",
    "美洲其他": r"canada|canadian|mexico|brazil|argentina|加拿大|墨西哥|巴西",
    "非洲": r"africa(?:n)?|nigeria|kenya|egypt|非洲|尼日利亚|肯尼亚|埃及",
    "大洋洲": r"australia(?:n)?|new zealand|澳大利亚|澳洲|新西兰",
}

ALIASES = {
    "Apple": ["苹果公司", "蘋果公司", "iPhone"], "Nvidia": ["英伟达", "輝達", "辉达"],
    "Tesla": ["特斯拉"], "Microsoft": ["微软", "微軟"], "Amazon": ["亚马逊", "亞馬遜"],
    "Alphabet": ["谷歌"], "Boeing": ["波音"], "AMD": ["超微半導體"], "TSMC": ["台积电", "台積電", "TSMC"],
    "OpenAI": ["OpenAI", "ChatGPT"], "Toyota": ["丰田", "豐田", "Toyota"], "BYD": ["BYD", "比亚迪", "比亞迪"],
    "Alibaba": ["Alibaba", "阿里巴巴", "阿里云"], "Tencent": ["Tencent", "腾讯", "騰訊"],
    "Federal Reserve": ["Federal Reserve", "Fed", "FOMC", "美联储", "聯準會"],
    "ECB": ["ECB", "European Central Bank", "欧洲央行"], "SEC": ["SEC", "Securities and Exchange Commission"],
    "Bank of Japan": ["BOJ", "Bank of Japan", "日本央行", "日本银行", "日本銀行"],
    "Bank of England": ["Bank of England", "BoE", "英国央行", "英國央行"],
    "中国证监会": ["中国证监会", "证监会", "CSRC"], "中国人民银行": ["中国人民银行", "人民银行", "PBOC"],
}
CHANNELS = {"aggregator": "聚合订阅", "media": "财经媒体", "official": "机构公告"}


def _compile(rules):
    # The first Chinese alternative starts the substring-matching part. Numbers
    # directly following a Chinese verb are not word suffixes.
    result = {}
    for key, value in rules.items():
        english, chinese = re.split(r"\|(?=[\u3400-\u9fff])", value, maxsplit=1)
        result[key] = re.compile(r"(?<![a-z0-9])(?:" + english + r")(?![a-z0-9])|" + chinese, re.I)
    return result


_PLACES, _PHASES = map(_compile, (PLACES, PHASES))


@lru_cache(maxsize=1)
def _actors():
    names = {key: set(items) for key, items in ALIASES.items()}
    for company in load_company_mapping()["companies"]:
        names.setdefault(company["company"], set()).update(company["aliases"])
        symbol = company["ticker"]
        if len(symbol) >= 3 and symbol not in {"COST", "DOW", "CAT", "COP"}:
            names[company["company"]].add(symbol)
    by_alias = {alias.casefold(): key for key, aliases in names.items() for alias in aliases}
    patterns = [re.escape(alias) if re.search(r"[\u3400-\u9fff]", alias)
                else r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])"
                for alias in sorted(by_alias, key=lambda a: (-len(a), a))]
    return by_alias, re.compile("|".join(patterns), re.I | re.ASCII)


@lru_cache(maxsize=1)
def _sources():
    return {s.name: s for s in load_rss_sources()}


def attribution(source, publisher, channel=""):
    """A ticker, a section and an unnamed aggregator are not independent outlets."""
    mapping = _sources()
    sources = split_multi_value(source)
    channels = {mapping[s].channel if s in mapping else (channel or "media") for s in sources}
    families = set()
    # A vertical bar often separates a station name from its slogan, not two publishers.
    labels = {name.strip() for name in publisher.split(";") if name.strip()}
    for label in labels or sources:
        item = mapping.get(label)
        if (item and item.channel == "aggregator") or (channel == "aggregator" and label in sources):
            continue
        name = (item.publisher if item else "") or label
        normalized = name.lower().split("|")[0].strip().removeprefix("www.").removesuffix(".com")
        aliases = {"the new york times": "nyt", "new york times": "nyt", "the motley fool": "motley fool",
                   "the guardian": "guardian", "bbc news": "bbc", "yahoo! finance": "yahoo finance"}
        families.add(aliases.get(normalized, normalized))
    return tuple(sorted(families)), tuple(sorted(channels))


def clean_title(title, publisher):
    label = unicodedata.normalize("NFKC", title).strip()
    headline, _, suffix = label.rpartition(" - ")
    if headline and suffix in publisher.split(";"):
        label = headline
    return label


@lru_cache(maxsize=50000)
def headline_features(title):
    names, pattern = _actors()
    actors = tuple(sorted({names[m.group().casefold()] for m in pattern.finditer(title)}))
    places = tuple(k for k, r in _PLACES.items() if r.search(title))
    hits = financial_hits(title)
    phase = next((k for k, r in _PHASES.items() if r.search(title)), "报道")
    return actors, places, hits, phase


def incident_key(title, actions):
    """Only bind highly specific action/issuer pairs, never a regulator alone."""
    if "偿债与破产" in actions:
        match = re.search(r"\b([A-Z][A-Za-z&-]{3,})\s+(?:(?:Communications|Inc\.?|Corp\.?)\s+)?"
                          r"(?:[Ff]iles|[Ff]iled|[Ff]iling|[Ss]eeks)\b.{0,40}?(?:[Cc]hapter 11|[Bb]ankruptcy)", title)
        if match and match[1].lower() not in {"company", "giant", "chain", "group", "maker", "retailer", "firm", "brand", "operator", "business", "bank"}:
            return "filing:" + match[1].casefold()
    if "立案" in title and "证监会" in title:
        match = re.search(r"(?:^|[,!])([A-Za-z\u4e00-\u9fff]{2,6})(?=[:(]|[遭被]证监会)", title)
        if match and not re.search("违规|涉嫌|信息|股东|公司|违法|公告|突发|披露", match[1]):
            return "inquiry:" + match[1]
    return ""


_NOISE = CONTENT_STOPWORDS | {
    "stocks", "stock", "price", "market", "markets", "today", "yesterday", "week", "says", "news",
    "shares", "why", "report", "reports", "update", "year", "new", "buy", "best", "top", "investors",
    "million", "billion", "inc", "company", "companies", "just", "watch", "here", "live", "video",
}


def anchor_tokens(title):
    lower = title.casefold()
    tokens = {s for s in re.findall("[a-z0-9]+", lower) if len(s) > 1 and s not in _NOISE}
    for word in re.findall(r"[\u3400-\u9fff]+", lower):
        tokens.update(word[i:i + 2] for i in range(len(word) - 1))
    return frozenset(tokens)


def canonical_link(value):
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return ""
        query = "&".join(p for p in parts.query.split("&")
                         if not p.lower().startswith(("utm_", "fbclid=", "gclid=", "guccounter=")))
        path = parts.path.rstrip("/")
        if not path and not query:
            return ""
        return parts.hostname.removeprefix("www.") + path + ("?" + query if query else "")
    except ValueError:
        return ""
