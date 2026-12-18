"""Material financial headlines. Routing is independent of sentiment and popularity."""
from __future__ import annotations

import re
from functools import lru_cache

# Distinguish an actual release from commentary, a calendar preview or a prediction.
_RELEASES = {
    "央行决议": (
        r"^monetary policy decisions?$|issues? (?:an? )?FOMC statement|"
        r"^change in the guideline for money market operations|^statement on monetary policy\b|"
        r"\b(?:fed|fomc|ecb|boj|bank of (?:england|japan|canada)|central bank)\b.{0,36}"
        r"\b(?:cuts?|raises?|hikes?|holds?|keeps?|leaves?|lowers?|lifts?)\b.{0,25}\b(?:rates?|target range)\b|"
        r"\b(?:fed|ecb|boj) (?:emergency |surprise |unexpected )?(?:interest )?rate (?:hike|cut) of \d|"
        r"(?:央行|美联储|美聯儲|聯準會|人民银行|金管局|日本銀行|日本银行).{0,18}"
        r"(?:降准|降息|加息|升息|减息|下调存款准备金率|上调政策利率|下调政策利率|维持.{0,8}利率|利率.{0,6}不变)|"
        r"贷款市场报价利率.{0,8}(?:公告|下调|上调|不变)|LPR.{0,8}(?:下调|上调|维持不变)"
    ),
    "关键经济数据": (
        r"(?:美国|美國).{0,15}(?:非农|非農|CPI|PPI|失业率|失業率).{0,35}(?:万人|萬人|[%％]|就业人数|就業人數)|"
        r"\b(?:non[- ]?farm payrolls?|US (?:CPI|PPI|NFP))\b.{0,55}(?:[+−-]?\d[\d,.]*\s*(?:K\b|%|thousand)|unchanged)|"
        r"\b(?:CPI for all items|PPI for final demand|total nonfarm payroll employment)\b|"
        r"\b(?:nonfarm payrolls?|consumer price index|CPI|PPI|GDP|payrolls|unemployment rate|inflation|retail sales|PMI)\b"
        r".{0,50}(?:\d[.,\d]*\s*%|\d[\d,]*k\b|\d{1,3},\d{3})|"
        r"^(?:gross domestic product|personal income and outlays|U\.S\. international transactions|"
        r"U\.S\. international trade in goods|the employment situation)\b|^GDP,? \((?:advance|second|third) estimate\)|"
        r"^\d+(?:年\d+)?月份?(?:国民)?经济运行|"
        r"(?:居民消费价格|工业生产者出厂价格|国内生产总值|社融|社会融资规模|金融统计数据|采购经理指数|非农就业|中国.{0,5}PMI)"
        r".{0,26}(?:同比|环比|增长|下降|报告|统计|运行情况|增加|公布|[0-9]+[.0-9]*%)"
    ),
    "重大业绩变化": (
        r"\b(?:profit warning|restates? (?:its )?(?:earnings|results|financial statements)|"
        r"(?:slashes|cuts|withdraws|suspends|lowers|raises) (?:its |full.year |annual |revenue |profit |earnings |fy\d* ){0,4}"
        r"(?:guidance|outlook|forecast|projections)|earnings (?:plunge|collapse)|going concern warning)\b|"
        r"业绩(?:大幅)?(?:预亏|变脸|爆雷|预警)|由盈转亏|盈警|盈利警告|财报重述|財報重編|"
        r"(?:大幅)?(?:下调|撤回|上调).{0,8}(?:盈利预测|业绩指引|全年利润|营收预期)|"
        r"(?:净利[润潤]?|净亏损).{0,10}(?:暴跌|骤降|预减|下降[5-9]\d%)"
    ),
    "并购与重大资本支出": (
        r"\b(?:agrees? to (?:buy|acquire|merge)|enters? (?:into )?(?:a )?definitive (?:merger|acquisition) agreement|"
        r"launches? (?:a )?(?:tender|takeover) offer|(?:plans?|announces?) .{0,8}\$\d[\d,.]* (?:billion|bn) (?:expansion|investment))\b|"
        r"重大资产重组|要约收购|吸收合并|签署.{0,12}(?:收购|合并)协议|拟.{0,8}(?:百亿|\d+亿元).{0,6}收购"
    ),
    "信用及金融机构危机": (
        r"\b(?:files? (?:for )?(?:chapter (?:7|11)|bankruptcy)|enters? (?:administration|receivership)|"
        r"(?:misses|fails to make) (?:a |its )?(?:coupon|debt|bond|interest) payment|"
        r"(?:bank|lender) (?:collapses|fails|seized|closed by)|bank run|emergency liquidity assistance|"
        r"cuts? .{0,35}sovereign (?:credit )?rating|downgrades? .{0,40}(?:sovereign|to junk))\b|"
        r"实质性违约|未按期(?:足额)?(?:兑付|偿付)|未能如期兑付|申请破产|破产清算|"
        r"银行.{0,8}(?:被接管|倒闭|挤兑)|主权信用评级.{0,8}下调|下调.{0,12}主权(?:信用)?评级"
    ),
    "交易中断与退出": (
        r"\b(?:trading halt|trading (?:in .{1,45} )?(?:halted|suspended)|halts trading|suspends trading|"
        r"market.wide circuit breaker|to be delisted|delisting notice|notice of delisting)\b|"
        r"暂停交易|触发熔断|终止上市|强制退市|决定退市|停牌核查|临时停牌|停牌的公告|股票交易严重异常波动"
    ),
    "金融执法与重大罚款": (
        r"\b(?:SEC|CFTC|FCA) (?:charges|sues|fines|orders|suspends)\b|"
        r"\b(?:fined|fines|penalty of|settlement of)\b.{0,40}[$€£]\s*\d[\d,.]*\s*(?:billion|bn)\b|"
        r"证监会.{0,15}(?:立案|行政处罚|罚没|查处)|被.{0,6}证监局立案|财务造假.{0,12}(?:起诉|公诉|处罚)|立案告知书|行政处罚事先告知书|"
        r"(?:罚款|罚没).{0,8}\d+\.?\d*亿"
    ),
    "市场剧烈波动": (
        r"(?:\b(?:shares|stocks?|index|oil|futures|bitcoin|S&P 500|Nasdaq)\b.{0,25}"
        r"\b(?:plunges?|tumbles?|crashes?|surges?|soars?|sinks?|dives?)\b.{0,14}(?:[5-9]|\d{2,})[.0-9]*%|"
        r"(?:股价|股指|沪指|恒指|纳指|美股|原油|金价|人民币).{0,12}(?:暴跌|暴涨|闪崩|熔断|重挫))"
    ),
}
_PATTERNS = {k: re.compile(v, re.I) for k, v in _RELEASES.items()}
_SPECULATION = re.compile(
    r"\b(?:may|could|might|would|will|expects?|expected to|forecasts?|predicts?|likely to|"
    r"preview|bets? on|odds of|prepares? for|set to|rumou?r|what if|risk of|avoids?|averts?)\b|"
    r"预计|有望|或将|料将|可能|假如|猜测|预测|前瞻|传闻|网传|会否|风险提示|避免|未发生|不会|无意|案例汇编|[?？]",
    re.I,
)
_NEGATION = re.compile(
    r"\b(?:denies|deny|denied|did not|does not|not filing|no plans?|no evidence|false reports?|"
    r"rules? out|refutes?|correction|retracts?)\b|澄清|否认|辟谣|更正|撤回公告|不实|并无|并未|未被立案", re.I,
)


@lru_cache(maxsize=32768)
def material_hit(title: str) -> tuple[str, str]:
    """Return the category and exact cue, never a price/impact prediction."""
    for name, pattern in _PATTERNS.items():
        if m := pattern.search(title):
            return name, m.group()
    return "", ""


def material_phase(title, phase):
    if _NEGATION.search(title):
        return "否认/更正"
    if phase == "否认/更正":
        return phase
    if _SPECULATION.search(title):
        return "传闻/待核"
    return phase


def decision_key(title, source, category, published):
    """Unify a decision's translations, not different banks or different meetings."""
    if category != "央行决议":
        return ""
    banks = {
        "BOJ": r"\b(?:BOJ|bank of japan)\b|日本央行|日本銀行|日本银行",
        "ECB": r"\b(?:ECB|european central bank)\b|欧洲央行|歐洲央行",
        "Fed": r"\b(?:FOMC|Federal Reserve|the Fed|Fed)\b|美联储|聯準會|美聯儲",
        "BoE": r"\b(?:bank of england|BoE)\b|英国央行|英國央行",
    }
    names = {name for name, pattern in banks.items() if re.search(pattern, title, re.I)}
    main = {"BOJ Releases": "BOJ", "ECB News": "ECB", "Fed Monetary Policy": "Fed",
            "Fed Releases": "Fed", "Bank of England": "BoE"}
    names.update(main[s] for s in source.split(";") if s in main)
    if len(names) == 1:
        return f"policy:{names.pop()}:{published.date()}"
    return ""
