"""Financial coverage boundaries shared by RSS, archive views, briefs and monitoring.

A ticker subscription, company name, sector guess or negative tone is not by
itself a financial event. Match public headline/synopsis, never model-only text.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

import pandas as pd
from src.major_events import material_hit


# Each pair is an English word pattern and a Chinese substring pattern.
TOPICS = {
    "央行与资金面": (
        r"money market operations|policy rate|monetary policy decisions?|quantitative easing|balance sheet runoff|"
        r"bank of japan|BOJ|reserve requirement|reverse repos?|basis points?|emergency lending|liquidity injection",
        r"公开市场业务|逆回购|再贷款|存款准备金|流动性投放|贷款市场报价利率|中期借贷便利|社会融资规模|金融统计数据|货币供应量|LPR|MLF|降息|降准"),
    "经济数据与市场异动": (
        r"nonfarm|economic indicators?|personal consumption expenditures|consumer price index|producer price index|"
        r"core PCE|job openings|wage growth|economic projections|GDPNow|oil holds gain|dollar (?:slips|rises|falls)|"
        r"financial regulation|financial sector|credit downgrade|bondholders?|commercial paper|sovereign rating",
        r"经济运行|规模以上工业|出厂价格|固定资产投资|商品住宅销售价格|对外贸易|外汇储备|"
        r"融资融券|龙虎榜|游资动向|北向资金|港股通|沪股通|深股通|主力净流入|(?:A股|个股|股价).{0,6}(?:大跌|暴涨)|复牌|商誉减值|资产减值|股权质押|质押平仓"),
    "股票与指数": (
        r"stocks?|equities|equity markets?|share (?:price|sale|repurchase)s?|shares (?:rise|rally|surge|jump|gain|drop|fall|slide|sink|slip|plunge|tumble|soar|up|down|of|close|open)\w*|shanghai composite|"
        r"wall street|nasdaq|nyse|s&p 500|dow jones|dow futures|ftse|nikkei|hang seng|market cap|market rally|bull market|bear market|price target|analyst rating|valuations?|trading session|short sellers?",
        r"[AH]股|美股|港股|台股|股市|股票|股价|股價|股指|个股|上证|深证|沪深|沪指|深成指|创业板|科创板|恒生指数|恒指|道指|纳指|標普|标普|台積電股|市值|市盈率|涨停|跌停|漲停|大盤|主力资金|上市公司"),
    "业绩与展望": (
        r"earnings|revenues?|operating (?:income|loss|margin)|net (?:income|loss|profit)|profits?|profitability|cash flow|balance sheet|quarterly results|financial results|sales (?:rise|fall|growth|forecast|decline)|eps|ebitda|gross margin|guidance cut|cuts? (?:its )?(?:annual )?guidance",
        r"营收|營收|财报|財報|净利|淨利|利润|利潤|獲利|业绩|業績|亏损|虧損|毛利率|现金流|每股收益|每股盈餘|预增|预亏|盈利预警|业绩指引"),
    "融资与并购": (
        r"ipos?|mergers?|acquisitions?|takeover|buyout|buybacks?|dividends?|raises? \$[\d,.]+|funding round|capital raise|going public|goes public|shareholders?|private equity|venture capital|spin-?off|acquires?|capital spending|capex",
        r"并购|併購|收购|收購|股权|股權|增发|定增|募资|融资|融資|上市申请|挂牌上市|上市聆讯|首次公开发行|回购|回購|分红|配息|股息|股东|股東|资本开支|重大资产重组"),
    "债券与信用": (
        r"bond (?:market|prices?|yields?|sales?|funds?)|(?:corporate|municipal|government|sovereign|treasury|junk) bonds?|treasur(?:y|ies)|debt|credit (?:rating|risk|spread|market)|fixed income|refinancing",
        r"债券|債券|国债|國債|美债|美債|城投债|可转债|信用评级|信用利差|债务|債務|公債|債市|债市|债基|债权人|债转股"),
    "偿债与破产": (
        r"bankrupt(?:cy)?|chapter (?:7|11)|insolven(?:t|cy)|debt default|defaults on|misses (?:interest |debt )?payment|bank run|liquidity crisis|fails? to repay",
        r"债[券务项]?违约|債[券務]?違約|债券逾期|无力偿债|未能兑付|破产|破產|资不抵债|债务危机|挤兑|流动性危机|债务重整"),
    "停牌与退市": (
        r"delist(?:ed|ing|s)?|trading (?:halts?|suspended|suspension)|halts? trading|circuit breakers?",
        r"停牌|退市|下市风险|暂停上市|暫停交易|暂停交易|触发熔断"),
    "财务与证券违规": (
        r"(?:financial|accounting|securities|investment|bank|mortgage) fraud|insider trading|market manipulation|accounting scandal|misstated earnings|ponzi scheme",
        r"财务造假|財務造假|财报造假|证券欺诈|内幕交易|內線交易|操纵股价|操纵证券市场|信披违法|信息披露违法|违规披露|非法集资|虚增利润"),
    "金融监管": (
        r"sec (?:charges|probes?|investigat\w*|filings?|rules?|fines?|sues|approves?|enforcement)|securities and exchange commission|banking regulation|financial regulators?|capital requirements?|basel iii",
        r"证监会|證監會|证券监管|金融监管|证券交易所|深交所|上交所|北交所|交易所问询|港交所|金管會|金管局|银行监管|金融稳定"),
    "银行信贷与保险": (
        r"banks?|banking|bankers?|lenders?|loans?|credit cards?|interest payments?|deposits?|mortgages?|insurers?|insurance premiums?|credit unions?",
        r"银行|銀行|信贷|貸款|贷款|存款|房贷|房貸|按揭|不良贷|信用卡|保费|保險業|险企|保险公司|理财产品|商业保险"),
    "利率与宏观": (
        r"central banks?|federal reserve|the fed|fed (?:chair|rate|governor|decision|meeting|policy)|fomc|ecb|interest rates?|rate (?:cuts?|hikes?)|inflation|deflation|monetary policy|recession|payrolls?|unemployment|jobless claims|labor market|jobs report|gdp|cpi|ppi|pmi|economic (?:growth|data|outlook|slowdown)|economy|retail sales|consumer (?:spending|confidence|prices)|fiscal policy|budget deficit",
        r"央行|人民银行|美联储|美聯儲|聯準會|降息|加息|升息|降准|利率|通胀|通膨|通缩|通货膨胀|经济增长|经济数据|经济衰退|失业率|非农|货币政策|财政政策|国内生产总值|消费价格|社会消费品零售|采购经理指数"),
    "汇率与商品": (
        r"forex|exchange rates?|foreign exchange|currenc(?:y|ies)|dollar index|yuan|yen|sterling|euro (?:rises|falls|gains|slides)|crude oil|brent crude|opec|(?:oil|gold|silver|copper|gas|commodity|gasoline|wheat) (?:price\w*|futures|rises?|falls?|rall\w*|gains?|slips?|surges?|drops?)|commodities|futures",
        r"汇率|匯率|人民币|人民幣|美元指数|外汇|外匯|日元|日圓|原油|油价|油價|金价|金價|黄金价格|大宗商品|期货|期貨|铜价|銀價|贵金属"),
    "投资与基金": (
        r"investors?|investments?|investing|invests? (?:up to )?\$\d[\d,.]*|hedge funds?|mutual funds?|etfs?|asset management|fund managers?|pension funds?|financial markets?|financial services|capital markets?|investment portfolio|retirement savings|401\(k\)",
        r"投资者|投資人|投资基金|投资组合|基金净值|私募|公募|证券投资|資產管理|资产管理|資本市場|资本市场|证券市场|资金流入|资金流出|北向资金|南向资金|指数基金"),
    "贸易与产业经济": (
        r"tariffs?|trade (?:war|deal|deficit|surplus|balance)|export controls?|imports?|exports?|industrial (?:output|production)|manufacturing (?:activity|output)|supply chain (?:costs?|disruptions?)|production costs?|job cuts?|layoffs?|housing market|home prices?|real estate|home sales",
        r"关税|關稅|进出口|出口管制|贸易顺差|贸易逆差|工业增加值|制造业景气|产能利用率|房地产|房地產|楼市|房价|房價|商品房销售|裁员|裁員|经营成本|产能过剩"),
    "数字资产": (
        r"bitcoin|crypto(?:currenc(?:y|ies))?|ethereum|stablecoins?|digital assets?",
        r"比特币|比特幣|以太坊|加密货币|加密貨幣|稳定币|穩定幣|数字资产"),
}

_PATTERNS = {
    tag: re.compile(r"(?<![a-z0-9])(?:" + en + r")(?![a-z0-9])|" + zh, re.I)
    for tag, (en, zh) in TOPICS.items()
}
OFFICIAL = {
    "BLS Public Data": "关键经济数据", "St. Louis Fed FRED": "关键经济数据",
    "巨潮资讯·业绩与风险": "上市公司披露", "巨潮资讯·停牌": "停牌与退市",
    "巨潮资讯·立案": "金融监管",
    "Nasdaq Trade Halts": "停牌与退市", "Fed Monetary Policy": "央行与资金面",
    "ECB Statistics": "利率与宏观", "BEA Releases": "利率与宏观",
    "US CPI": "利率与宏观", "US PPI": "利率与宏观", "US Employment": "利率与宏观",
    "CFTC Releases": "金融监管", "HKMA Releases": "金融监管",
    "人民银行公开市场": "央行与资金面", "证监会要闻": "金融监管",
    "Fed Releases": "利率与宏观", "Fed Speeches": "利率与宏观", "ECB News": "利率与宏观",
    "Bank of England": "利率与宏观", "SEC Releases": "金融监管", "BIS Press": "银行信贷与保险",
    "EIA Energy": "汇率与商品",
}
URGENT = {"偿债与破产", "停牌与退市", "财务与证券违规"}
CAUTION = {"金融监管", "债券与信用", "银行信贷与保险", "贸易与产业经济"}


@lru_cache(maxsize=50000)
def financial_hits(text: str):
    result = {key: m.group() for key, term in _PATTERNS.items() if (m := term.search(text))}
    category, hit = material_hit(text)
    if category:
        result[category] = hit
    return result


def evidence(title: str, summary: str, source: str, publisher: str = ""):
    """Prefer the headline. Never infer a topic from an aggregator's other headlines."""
    title = unicodedata.normalize("NFKC", title).strip()
    lead, _, tail = title.rpartition(" - ")
    if lead and tail in publisher.split(";"):
        title = lead
    if not title:
        return {}
    hits = financial_hits(title)
    if "Google News" not in source and summary:
        synopsis = financial_hits(unicodedata.normalize("NFKC", summary[:600]))
        if synopsis:
            # A benign-looking title may have a material development in the synopsis.
            hits = {**{k: f"摘要 · {v}" for k, v in synopsis.items() if not hits or k in URGENT}, **hits}
    if hits:
        return hits
    for name in source.split(";"):
        if name.strip() in OFFICIAL:
            return {OFFICIAL[name.strip()]: f"机构 · {name.strip()}"}
    return {}


def relevant(record):
    return bool(evidence(*(str(record.get(field) or "") for field in ("title", "summary", "source", "publisher"))))


def financial_frame(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return frame
    public = frame.reindex(columns=["title", "summary", "source", "publisher"]).fillna("").astype(str)
    return frame.loc[[bool(evidence(*row)) for row in public.itertuples(index=False, name=None)]].copy()
