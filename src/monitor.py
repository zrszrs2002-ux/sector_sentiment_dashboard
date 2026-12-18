"""Event monitoring independent of model availability. All times are UTC.

Keep the underlying event IDs; the additional thread index is a view, not a
rewrite. Only headline, RSS synopsis and provenance are exposed to this view.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from hashlib import sha256
from math import isfinite
from statistics import median
import re

import pandas as pd

from src.finance_scope import CAUTION, URGENT, evidence
from src.major_events import decision_key, material_hit, material_phase
from src.monitor_rules import (anchor_tokens, attribution, canonical_link,
                               clean_title, headline_features, incident_key)
from src.rss_sources import split_multi_value


TEXT = ("article_id", "event_id", "title", "summary", "url", "source", "publisher", "language",
        "sector", "risk_category", "topic", "sentiment_engine", "tickers", "time_parse_error", "channel",
        "macro_key", "macro_pair")
COLUMNS = [*TEXT, "published_at", "collected_at", "risk_intensity", "sentiment_score"]
DIMS = {"actions": "议题", "actors": "主体", "places": "地区提及", "sectors": "板块",
        "channels": "渠道", "families": "发布方", "languages": "语种", "risks": "风险标签"}
WINDOW = pd.Timedelta(days=7)


def combine(archive, observations, end):
    """Filter before joining: a later observation cannot introduce a source into replay."""
    frames = []
    for frame, scored in ((archive, True), (observations, False)):
        if frame.empty:
            continue
        if "processing_error" in frame:
            frame = frame[frame.processing_error.fillna("").eq("")]
        selected = frame.reindex(columns=COLUMNS).copy()
        for field in ("published_at", "collected_at"):
            selected[field] = pd.to_datetime(selected[field], format="mixed", utc=True, errors="coerce")
        selected = selected[selected.published_at.between(end - pd.Timedelta(days=30), end, inclusive="right")
                            & selected.collected_at.le(end)].copy()
        selected["scored"] = scored
        frames.append(selected)
    if not frames:
        return pd.DataFrame()
    data = pd.concat(frames, ignore_index=True)
    for field in TEXT:
        data[field] = data[field].fillna("").astype(str).str.strip()
    data = data[data.article_id.ne("") & data.title.ne("")].copy()
    data["macro_dispute"] = False
    facts = data[data.macro_pair.ne("")].sort_values("collected_at", kind="stable")
    if not facts.empty:
        current = facts.drop_duplicates(["macro_key", "source"], keep="last")
        sizes = current.groupby("macro_key").macro_pair.nunique()
        data["macro_dispute"] = data.macro_key.isin(sizes[sizes.gt(1)].index)
    # Prefer the scored version, but retain all feed labels and earliest actual observation.
    # Some legacy exports reuse IDs across headline edits. Preserve the
    # versions without copying labels or scores between different inputs.
    repeated = data.article_id.duplicated(keep=False)
    if repeated.any():
        variants = data[repeated].groupby("article_id").title.transform("nunique")
        changed = variants.index[variants.gt(1)]
        data.loc[changed, "article_id"] = [
            f"{item}:{sha256(title.encode()).hexdigest()[:12]}"
            for item, title in data.loc[changed, ["article_id", "title"]].itertuples(index=False)
        ]
        repeated = data.article_id.duplicated(keep=False)
    if repeated.any():
        grouped = data[repeated].groupby("article_id", sort=False)
        data.loc[repeated, "collected_at"] = grouped.collected_at.transform("min")
        for field in ("source", "publisher", "tickers"):
            joined = grouped[field].agg(lambda values: ";".join(sorted(
                {s.strip() for v in values for s in v.split(";") if s.strip()})))
            data.loc[repeated, field] = data.loc[repeated, "article_id"].map(joined)
        data = data.drop_duplicates("article_id")
    return data.sort_values(["collected_at", "published_at", "article_id"], kind="stable").reset_index(drop=True)


def _number(value, default=None):
    try:
        v = float(value)
        return v if isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _report(item):
    title = clean_title(item["title"], item["publisher"])
    actors, places, _, phase = headline_features(title)
    hits = evidence(item["title"], item["summary"], item["source"], item["publisher"])
    major, cue = material_hit(title)
    phase = material_phase(title, phase)
    if "Google News" not in item["source"] and item["summary"]:
        summary = item["summary"][:600]
        if not major:
            major, cue = material_hit(summary)
            if major:
                hits = {**hits, major: "摘要 · " + cue}
                phase = material_phase(summary, phase)
        if material_phase(summary, "") == "否认/更正":
            phase = "否认/更正"
    families, channels = attribution(item["source"], item["publisher"], item["channel"])
    if item["macro_key"]:
        major = "关键经济数据"
        hits = {**hits, major: item["macro_key"]}
        if "official" in channels:
            families = ("bls",)
            phase = "官方序列" if item["time_parse_error"] == "precision: scheduled release" else "原文发布"
        else:
            phase = "快讯待核"
    # A feed subscription is not a company mention, and aggregated summaries
    # may contain unrelated headlines. Neither is used as a clustering anchor.
    if "Nasdaq Trade Halts" in item["source"] and "Resumption scheduled" in title:
        phase = "复牌安排"
    item.update(title=title, actors=actors, places=places, actions=tuple(hits), triggers=hits, major=major,
                phase=phase, families=families, channels=channels,
                languages=(item["language"] or "unknown",),
                sectors=(item["sector"],) if item["sector"] and item["scored"] else (),
                risks=tuple(sorted(split_multi_value(item["risk_category"]))),
                headline=re.sub(r"[\W_]+", "", title.casefold()), link=canonical_link(item["url"]),
                incident=(decision_key(title, item["source"], material_hit(title)[0], item["published_at"])
                          or incident_key(title, hits)), tokens=anchor_tokens(title),
                risk=_number(item["risk_intensity"], 0.0),
                tone=_number(item["sentiment_score"]) if item["scored"] else None)
    if "Google News" in item["source"] or "community" in channels:
        item["summary"] = ""
    if not item["scored"]:
        item["sector"] = ""
    return item


def _similar(a, b):
    left, right = a["tokens"], b["tokens"]
    shared = left & right
    if len(shared) < 3:
        return 0
    if a["incident"] and b["incident"] and a["incident"] != b["incident"]:
        return 0
    if a["actors"] and b["actors"] and not set(a["actors"]).intersection(b["actors"]):
        return 0
    # Do not merge identically worded updates for different stock codes, years or counts.
    nums_a = {t for t in left if t.isdigit() and len(t) >= 3}
    nums_b = {t for t in right if t.isdigit() and len(t) >= 3}
    if nums_a and nums_b and nums_a.isdisjoint(nums_b):
        return 0
    dice = 2 * len(shared) / (len(left) + len(right))
    action = set(a["actions"]).intersection(b["actions"])
    if a["actions"] and b["actions"] and not action:
        return 0
    if dice >= 0.73 and len(shared) >= 4:
        return dice
    if action and dice >= 0.55 and len(shared) >= 5 and (
        set(a["actors"]).intersection(b["actors"]) - {"SEC", "中国证监会", "FDA"} or nums_a & nums_b
        or len(shared) >= 8 and "中国证监会" not in a["actors"]
    ):
        return dice
    return 0


def thread_reports(frame):
    """Short-lived sparse headline index, with one canonical anchor per thread.

    Do not union by transitive similarity, ticker or topic alone. Contrasting
    accounts remain visible even when the sentiment guard split their model IDs.
    """
    groups, exact, postings = {}, {}, defaultdict(lambda: deque(maxlen=96))
    horizon = pd.Timedelta(hours=72)
    for record in frame.to_dict("records"):
        row = _report(record)
        if row["macro_key"]:
            # A recurring series URL is shared across months. Only combine
            # matching indicator AND statistical month, never adjacent releases.
            slot = "release:" + row["macro_key"]
            row["basis"] = "同指标与统计期" if slot in groups else "首见"
            groups.setdefault(slot, []).append(row)
            continue
        stamp = row["published_at"]
        keys = []
        # All Nasdaq notices use the same landing page. Only the symbol and
        # original ET halt timestamp identify a halt (including its updates).
        halt = row["source"] == "Nasdaq Trade Halts"
        filing = row["source"].startswith("巨潮资讯·")
        if halt:
            row["link"] = "halt:" + " · ".join(row["title"].split(" · ")[:2])
        if row["incident"].startswith("policy:"):
            keys.append(("issuer", row["incident"]))
        if row["event_id"]:
            keys.append(("event", row["event_id"]))
        if len(row["headline"]) >= 10 and not filing:
            keys.append(("title", row["headline"]))
        if row["link"]:
            keys.append(("link", row["link"]))
        if row["incident"] and not filing and not row["incident"].startswith("policy:"):
            keys.append(("issuer", row["incident"]))
        found = None
        for key in keys:
            ref = exact.get(key)
            if ref is not None and abs(stamp - groups[ref][0]["published_at"]) <= WINDOW:
                other_key = groups[ref][0]["incident"]
                if row["incident"].startswith("policy:") and other_key and row["incident"] != other_key:
                    continue
                found = ref
                row["basis"] = {"event": "存档事件", "title": "同标题", "link": "同链接",
                                "issuer": "同主体与行动"}[key[0]]
                break
        if found is None and not halt and not filing:
            candidates = Counter()
            for token in row["tokens"]:
                bucket = postings.get(token)
                if bucket:
                    # Hot words should cool down after a burst. The input is
                    # ordered by collection, not by (potentially backfilled) publication.
                    while bucket and row["collected_at"] - groups[bucket[0]][0]["collected_at"] > WINDOW:
                        bucket.popleft()
                if bucket and len(bucket) < bucket.maxlen:
                    candidates.update(bucket)
            best = 0
            for ref, count in sorted(candidates.items(), key=lambda p: (-p[1], p[0]))[:20]:
                if count < 3:
                    break
                anchor = groups[ref][0]
                if abs(stamp - anchor["published_at"]) > horizon:
                    continue
                score = _similar(row, anchor)
                if score > best:
                    best, found = score, ref
                    row["basis"] = f"标题线索 {score:.0%}"
        if found is None:
            found = row["article_id"]
            groups[found] = []
            row["basis"] = "首见"
            if not halt and not filing:
                for token in row["tokens"]:
                    postings[token].append(found)
        groups[found].append(row)
        for key in keys:
            exact[key] = found
    return groups


def breadth(rows):
    """Conservative diversity proxy, not proof of independence or truth.

    A publisher, normalized headline or destination can contribute at most
    once. One merged article cannot contribute more than one voice.
    """
    names, titles, links, evidence = set(), set(), set(), []
    for row in sorted(rows, key=lambda r: (len(r["families"]), r["collected_at"], r["article_id"])):
        if row["headline"] in titles or row["link"] and row["link"] in links:
            continue
        available = set(row["families"]) - names
        if not available or set(row["channels"]) == {"community"}:
            continue
        names.add(min(available))
        titles.add(row["headline"])
        links.add(row["link"])
        evidence.append(row)
    return evidence


def _union(rows, field):
    return tuple(sorted({v for row in rows for v in row[field]}))


def _classify(rows, diverse, recent):
    if any(r.get("macro_dispute") for r in rows):
        return "P2", ("数值待核", "同一统计期的最新两路季调值不一致")
    if all(r["phase"] == "快讯待核" for r in rows):
        return "P2", ("美国宏观快讯", "尚无官方证据")
    # Do not treat a denial, rumour, or an official item on a *different*
    # aspect of a story as verification of a severe claim.
    critical = [r for r in rows if (r["major"] or URGENT.intersection(r["actions"]) or r["risk"] >= 75)
                and r["phase"] not in {"否认/更正", "传闻/待核", "复牌安排"}]
    primary = any("official" in r["channels"] for r in critical)
    denied = any(r["phase"] == "否认/更正" for r in rows)
    reasons = sorted({r["major"] for r in rows if r["major"]})
    if any(r["phase"] == "复牌安排" for r in rows):
        return "P3", ("交易所已列复牌时间",)
    if critical and not reasons:
        reasons.append("财经风险线索")
    if denied:
        reasons.append("含否认或更正")
    if any(r["phase"] == "传闻/待核" for r in rows):
        reasons.append("有待核说法")
    if len(recent) >= 3:
        reasons.append("近6小时多源扩散")
    tones = [r["tone"] for r in diverse if r["tone"] is not None]
    if tones and min(tones) <= -0.35 and max(tones) >= 0.35:
        reasons.append("多源情绪分化")
    consistent = any(len(breadth([r for r in critical if trigger in r["actions"]])) >= 2
                     for trigger in URGENT.union(r["major"] for r in critical if r["major"])) if len(critical) >= 2 else False
    if not denied and (primary or consistent):
        return "P1", tuple(reasons + ["机构发布" if primary else "多源同类线索"])
    if any(r["major"] or URGENT.intersection(r["actions"]) or r["risk"] >= 60 for r in rows):
        return "P2", tuple(reasons or ["风险待核"])
    if len(diverse) >= 2 and (reasons or any(CAUTION.intersection(r["actions"]) for r in rows)):
        return "P2", tuple(reasons or ["多源关注"])
    return "P3", tuple(reasons)


def situations(groups, end, hours, previous=None):
    """Active publication window; event dossiers retain the earlier context separately."""
    start = end - pd.Timedelta(hours=hours)
    events = []
    for key, history in groups.items():
        rows = [r for r in history if start < r["published_at"] <= end and r["collected_at"] <= end]
        if not rows:
            continue
        latest = max(rows, key=lambda r: (r["published_at"], r["collected_at"]))
        diverse = breadth(rows)
        recent = breadth([r for r in rows if r["published_at"] > end - pd.Timedelta(hours=6)])
        priority, reasons = _classify(rows, diverse, recent)
        major = any(r["major"] and
                    r["phase"] not in {"否认/更正", "传闻/待核", "复牌安排"} for r in rows)
        major = (major or priority == "P1") and not any(r["phase"] in {"否认/更正", "复牌安排"} for r in rows)
        change = ""
        if previous is not None and any(r["collected_at"] > previous for r in rows):
            change = "有跟进" if any(r["collected_at"] <= previous for r in history) else "新发现"
        scored = {r["headline"]: r["tone"] for r in rows if r["tone"] is not None}
        fingerprint = sha256("\n".join(sorted(r["article_id"] for r in history)).encode()).hexdigest()
        event = {field: _union(rows, field) for field in DIMS}
        event.update(key=key, fingerprint=fingerprint, title=latest["title"], url=latest["url"],
                     latest=latest["published_at"], first=min(r["published_at"] for r in history),
                     observed=min(r["collected_at"] for r in history), reports=len(rows),
                     versions=len({r["headline"] for r in rows}), support=len(diverse),
                     primary=any("official" in r["channels"] for r in rows), recent=len(recent),
                     phase=latest["phase"], priority=priority, reasons=reasons, change=change, major=major,
                     risk=max(r["risk"] for r in rows), scored=len(scored),
                     negative=sum(t <= -0.35 for t in scored.values()),
                     ids=tuple(r["article_id"] for r in rows))
        events.append(event)
    if not events:
        return pd.DataFrame()
    return pd.DataFrame(events).sort_values(
        ["priority", "major", "recent", "support", "risk", "latest", "key"],
        ascending=[True, False, False, False, False, False, True], kind="stable").reset_index(drop=True)


def propagation(groups, events, end, hours):
    """Two clocks for a single cohort. Never interpret a batch import as a publication surge."""
    start = end - pd.Timedelta(hours=hours)
    step = pd.Timedelta(hours=hours) / 24
    bins = [dict(stamp=start + (i+1)*step, published=0, arrived=0, threads=set()) for i in range(24)]
    sources = Counter()
    lagged = invalid_time = 0
    for key in events.key:
        for row in groups[key]:
            pub, seen = row["published_at"], row["collected_at"]
            if not (start < pub <= end and seen <= end):
                continue
            if row["time_parse_error"] or seen < pub:
                invalid_time += 1
                continue
            for field, stamp in (("published", pub), ("arrived", seen)):
                pos = 23 - (end - stamp) // step
                bins[pos][field] += 1
                if field == "published":
                    bins[pos]["threads"].add(key)
            lagged += seen - pub >= pd.Timedelta(hours=1)
            for name in row["families"]:
                sources[name] += 1 / len(row["families"])
    for bucket in bins:
        bucket["threads"] = len(bucket["threads"])
    return pd.DataFrame(bins), sources, lagged, invalid_time


def _counts(groups, field, start, stop):
    counts, total, sources = Counter(), 0, set()
    for history in groups.values():
        rows = [r for r in history if start < r["published_at"] <= stop and r["collected_at"] <= stop]
        if rows:
            total += 1
            counts.update(_union(rows, field))
            for row in rows:
                sources.update(split_multi_value(row["source"]))
    return counts, total, sources


def shifts(groups, end, hours, field):
    """Robust share-of-voice vs preceding equal, observed windows. Avoid spikes on a new feed."""
    step = pd.Timedelta(hours=hours)
    current, total, sources = _counts(groups, field, end - step, end)
    windows = [_counts(groups, field, end - (i + 1) * step, end - i * step)
               for i in range(1, min(8, 720 // hours))]
    results = []
    for value, count in current.most_common():
        share = count / total
        history = [counts[value] / n for counts, n, other in windows if n >= 10 and sources
                   and len(other & sources) / len(other | sources) >= 0.6]
        baseline = median(history) if len(history) >= 3 else None
        # Suppress "new" dimensions created solely by adding feeds; require
        # previous sightings plus support in the current window.
        spike = False
        if baseline is not None and any(history) and count >= 4 and total >= 10:
            mad = median(abs(x - baseline) for x in history)
            spike = share >= 2 * baseline and share - baseline >= max(0.02, 4.45 * mad)
        results.append(dict(value=value, count=count, share=share, windows=len(history),
                            baseline=baseline, spike=spike))
    return pd.DataFrame(results, columns=["value", "count", "share", "windows", "baseline", "spike"])


def matches(history, ids, include="", exclude="", filters=None):
    """All constraints must be satisfied by one report, not different members of the thread."""
    def terms(text):
        return [v.strip().casefold() for v in re.split("[,，;；]", text) if v.strip()]
    wanted, blocked = terms(include), terms(exclude)
    for row in history:
        if row["article_id"] not in ids:
            continue
        if any(choices and not set(choices).intersection(row[field]) for field, choices in (filters or {}).items()):
            continue
        haystack = " ".join([row["title"], row["summary"], row["article_id"], row["event_id"],
                             row["publisher"], row["topic"], row["tickers"], *(s for field in DIMS for s in row[field])]).casefold()
        if (not wanted or any(w in haystack for w in wanted)) and not any(b in haystack for b in blocked):
            return True
    return False


def related(groups, key):
    """Adjacent leads, never counted as evidence for the selected event."""
    seed = groups[key]
    actors = set(_union(seed, "actors")) - {"SEC", "中国证监会", "中国人民银行"}
    actions = set(_union(seed, "actions"))
    tokens = {token for row in seed for token in row["tokens"] if len(token) >= 4}
    latest = max(r["published_at"] for r in seed)
    candidates = []
    for ref, reports in groups.items():
        if ref == key:
            continue
        best = None
        for row in reports:
            if abs(row["published_at"] - latest) > WINDOW:
                continue
            common = actions.intersection(row["actions"])
            shared = actors.intersection(row["actors"])
            anchors = tokens & row["tokens"]
            if not common or not (shared or len(anchors) >= 2):
                continue
            rank = (len(shared) * 2 + len(anchors), row["published_at"])
            if best is None or rank > best[0]:
                clues = sorted(shared or anchors)[:3] + sorted(common)
                best = rank, ref, row, " · ".join(clues)
        if best:
            candidates.append(best)
    return sorted(candidates, key=lambda c: c[0], reverse=True)[:5]


def dossier(event, history, end, hours):
    """Portable review material. No private state, model-only paragraphs or CSV formulas."""
    from src.ui_helpers import article_url
    evidence = []
    for row in sorted(history, key=lambda r: r["published_at"]):
        if row["collected_at"] > end or row["published_at"] > end:
            continue
        report = {k: row[k] for k in (
            "article_id", "event_id", "title", "source", "publisher", "language",
            "actors", "places", "phase", "triggers", "basis", "tone", "sentiment_engine", "time_parse_error", "macro_key",
        )}
        evidence.append(dict(report, url=article_url(row["url"]), active=row["article_id"] in event["ids"],
                             published_at=row["published_at"].isoformat(), collected_at=row["collected_at"].isoformat()))
    return dict(as_of=end.isoformat(), hours=hours, thread=event["key"], priority=event["priority"],
                reasons=event["reasons"], note="Headline signals for review, not verified facts.", reports=evidence)
