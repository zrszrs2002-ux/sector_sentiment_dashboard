"""Monitoring workbench: triage, evidence, shifts and collection quality."""
from __future__ import annotations

import json
from hashlib import sha256
from html import escape
import sqlite3

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src import macro_data, monitor_store, release_watch, ui_helpers
from src.news_collector import build_feed_configs, fast_scan
from src.config import MONITOR_DB
from src.data_loader import REAL_DATA_LABEL, DEMO_DATA_LABEL, collection_cutoffs, replay_time
from src.monitor import (DIMS, combine, dossier, matches, propagation, related, shifts, situations, thread_reports)
from src.monitor_rules import CHANNELS
from src.reading_ui import local_time, reader_state, remember, SECTOR_NAMES
from src.ui_helpers import apply_chart_theme, markdown_article_link


LEVELS = {"P1": "优先核查", "P2": "关注", "P3": "观察"}
LANG = {"en": "英文", "zh": "中文", "unknown": "未知"}
LABELS = {"channels": CHANNELS, "sectors": SECTOR_NAMES, "languages": LANG}


def _label(field, value):
    return LABELS.get(field, {}).get(value, value)


@st.cache_resource(max_entries=2, show_spinner=False)
def _cached_threads(digest, _frame):
    # Read-only graph, never store review state or filtered subsets here.
    return thread_reports(_frame)


def _threads(frame):
    # Large-frame cache hashes may sample rows. A single correction must
    # invalidate the graph even if the total number of articles is unchanged.
    digest = sha256(pd.util.hash_pandas_object(frame, index=False).values.tobytes()).hexdigest()
    return _cached_threads(digest, frame)


def _inputs():
    source = st.session_state.get("data_source_mode", REAL_DATA_LABEL)
    history = ui_helpers.load_dashboard_history(source)
    demo = source == DEMO_DATA_LABEL
    chosen = st.session_state.get("replay_as_of") if not demo else None
    end = pd.Timestamp.now(tz="UTC")
    replay = bool(chosen) or demo
    if demo and not history.empty:
        end = replay_time(history)
    elif chosen:
        end = min(end, pd.Timestamp(chosen))
    items, poll, health = pd.DataFrame(), {}, pd.DataFrame()
    if not demo:
        try:
            if not chosen and (times := monitor_store.poll_times(MONITOR_DB)):
                snapshot = st.sidebar.selectbox(
                    "监测回放 · 北京时间", ["最新", *times], key="monitor_snapshot",
                    format_func=lambda t: t if t == "最新" else (
                        pd.Timestamp(t).tz_convert("Asia/Shanghai").strftime("%m/%d %H:%M:%S")),
                    help="只影响舆情监测。若选择全局历史截止时点，则优先用全局时间。",
                )
                if snapshot != "最新":
                    end, replay = min(end, pd.Timestamp(snapshot)), True
            items = monitor_store.recent(MONITOR_DB, end)
            poll, health = monitor_store.health(MONITOR_DB, end)
        except (sqlite3.Error, OSError, ValueError):
            st.warning("快采记录不可读，请检查数据库。以下只显示可读记录。")
    merged = combine(history, items, end)
    if merged.empty and not replay and not history.empty:
        days = collection_cutoffs(history, end)
        if days:
            end, replay = days[0], True
            merged = combine(history, pd.DataFrame(), end)
            poll, health = {}, pd.DataFrame()
    if replay:
        st.info(("Demo replay · 演示数据" if demo else "Historical replay · 历史回放") +
                f"　{end:%Y-%m-%d %H:%M UTC}　使用当前规则，不代表实时动态。")
    if history.attrs.get("scoring_view") == "archive-fallback":
        st.caption("FinBERT 重读不完整，已评分部分使用采集存档；快采线索不填充情绪。")
    routes, calendar = pd.DataFrame(), None
    if not demo:
        try:
            routes = monitor_store.coverage(MONITOR_DB, end, build_feed_configs())
            slots = release_watch.schedule()
            tracked = ({source for slot in slots for source in slot["sources"]}
                       | set(macro_data.PROVIDERS) | macro_data.RAPID_MEDIA)
            documents = items[items.source.isin(tracked)].to_dict("records") if not items.empty else []
            calendar = release_watch.reconcile(slots, documents, monitor_store.alert_history(MONITOR_DB, end, 720), end)
        except (sqlite3.Error, OSError, ValueError, KeyError):
            st.warning("日程或巡检状态不完整，请检查监测库与发布日程配置。")
    return source, end, merged, poll, health, routes, calendar


def _quality(frame, health, poll, end, history):
    st.subheader("采集质量", anchor=False)
    if not frame.empty:
        lag = (frame.collected_at - frame.published_at).dt.total_seconds() / 60
        valid = lag.ge(0) & frame.time_parse_error.eq("")
        measured = lag[valid]
        a, b, c, d = st.columns(4)
        a.metric("首见延迟 P50", f"{measured.median():,.0f} 分" if len(measured) else "—")
        b.metric("首见延迟 P95", f"{measured.quantile(.95):,.0f} 分" if len(measured) else "—")
        c.metric("异常时间", f"{(~valid).sum():,}")
        d.metric("已有情绪评分", f"{frame.scored.mean():.0%}")
        st.caption("当前发布窗口 · 首见延迟 = 采集时间 − 发布时间。剔除负值与回退时间；首次接入的历史报道会拉长延迟。")
    if not history.empty:
        fresh = history[history.collected_at.gt(end-pd.Timedelta(hours=1))
                        & history.time_parse_error.eq("") & history.collected_at.ge(history.published_at)
                        & ~history.article_id.str.contains("-rev-", regex=False)]
        if not fresh.empty:
            delays = (fresh.collected_at-fresh.published_at).dt.total_seconds()/60
            st.markdown("#### 近 60 分钟首次采到的报道")
            a,b,c,d = st.columns(4)
            a.metric("有效样本", len(delays))
            b.metric("10 分钟内采到", f"{delays.le(10).mean():.0%}")
            c.metric("P50", f"{delays.median():,.1f} 分")
            d.metric("P95", f"{delays.quantile(.95):,.1f} 分")
            st.caption("按采到时间而非发布时间分组，含晚到和历史补录。仅精确时间样本，不计日程推算、摘要更正或缺少时刻的条目。")
            with st.expander("按入口定位慢源"):
                breakdown = delays.groupby(fresh.source).agg(
                    样本数="size", 中位分钟="median", P95分钟=lambda x:x.quantile(.95),
                    十分钟内=lambda x:x.le(10).sum()).sort_values("样本数",ascending=False)
                st.dataframe(breakdown.rename_axis("入口").reset_index().round(1),hide_index=True,width="stretch")
    if health.empty:
        st.info("这个时点没有逐路采集记录。下次快采或完整扫描后可看失败、限流和截断。")
        return
    st.markdown(f"#### 最近一轮　{local_time(poll['finished'])} 北京时间")
    ok = int(health.ok.sum())
    mode = {"priority": "重点巡检", "fast": "快采", "full": "完整采集",
            "flash": "发布窗口快线", "macro": "宏观数据核验"}.get(poll["mode"], "采集")
    st.write(f"{mode} · 联网 {poll['elapsed']:.1f} 秒 · "
             f"可用 {ok}/{len(health)} 路（含 {health.status.eq(304).sum()} 路未变） · "
             f"收到 {health.received.sum():,} 条，范围外 {health.filtered.sum():,} 条，"
             f"财经 {health.kept.sum():,} 条，新增 {health.added.sum():,} 条订阅记录。")
    errors = health.ok.eq(0) | health.truncated.gt(0) | health.invalid.gt(0)
    if errors.any():
        st.warning(f"{len(health)-ok} 路不可用或冷却中。{health.truncated.sum()} 条因上限未收，"
                   f"{health.invalid.sum()} 条条目无效。站点上游已移除的报道无法计数。")
    choices = st.radio("来源范围", ["全部订阅", "异常订阅"], horizontal=True)
    subset = health[errors].copy() if choices == "异常订阅" else health.copy()
    subset["status"] = [str(status) if ok else reason for status, ok, reason in zip(
        subset.status, subset.ok, subset.error, strict=True)]
    subset["channel"] = subset.channel.map(CHANNELS)
    for col in ("last_ok", "newest"):
        subset[col] = subset[col].map(local_time)
    subset = subset.sort_values(["ok", "streak", "truncated", "source"], ascending=[True, False, False, True])
    labels = {"source": "订阅", "ticker": "代码", "channel": "渠道", "status": "结果", "streak": "连败",
              "received": "收到", "filtered": "范围外", "kept": "财经", "added": "新增", "truncated": "截断", "invalid": "无效",
              "elapsed_ms": "耗时 ms", "last_ok": "上次可用", "newest": "最新发布"}
    st.dataframe(subset[list(labels)].rename(columns=labels), hide_index=True, width="stretch")
    st.caption("按订阅而非文章统计；同一篇可能经多条订阅抵达。304 表示服务器报告未变，不代表新发布。时间为北京时间。")


def _alerts(end, hours):
    st.subheader("预警记录", anchor=False)
    st.caption("按发现时刻筛选。重大单源首报先列 P2 待核，机构原件或多源支持可上调。"
               "超过 24 小时单列补报。一般报道回查 14 天，美国非农、CPI 和 PPI 回查 30 天。")
    try:
        entries = monitor_store.alert_history(MONITOR_DB, end, hours)
    except (sqlite3.Error, OSError):
        st.warning("预警日志暂不可读，请核对本机数据库。")
        return
    if not entries:
        st.info("此时段无已记录的预警变化。请同时确认有正常采集。")
        return
    a, b, c, d = st.columns(4)
    a.metric("首次预警 / 待核", sum(r["change"] in {"首次预警", "首报待核"} for r in entries))
    b.metric("进展 / 升级", sum(r["change"] in {"后续报道", "预警升级", "原件补齐", "序列更新待核"} for r in entries))
    c.metric("更正 / 复牌", sum(r["change"] in {"更正待核", "复牌安排"} for r in entries))
    d.metric("迟到补报", sum(r["change"] == "迟到补报" for r in entries))
    mode = st.radio("预警范围", ["全部", "优先核查", "首报待核", "预警升级", "美国宏观", "更正及复牌", "迟到补报"],
                    horizontal=True, key="alert_filter")
    def include(row):
        if mode == "美国宏观":
            return row["thread"].startswith("release:US ")
        if mode == "优先核查":
            return row["priority"] == "P1" and row["change"] != "迟到补报"
        if mode == "更正及复牌":
            return row["change"] in {"更正待核", "复牌安排"}
        return mode == "全部" or row["change"] == mode
    entries = [r for r in entries if include(r)]
    if not entries:
        st.info("此筛选下没有预警。")
        return
    limit = (len(entries)+11)//12
    page = st.number_input(f"预警页码 / {limit}", 1, limit, key="alerts_page_"+mode) if limit > 1 else 1
    for row in entries[(page-1)*12:page*12]:
        with st.container(border=True):
            st.caption(f"{local_time(row['detected'])} 发现　·　{row['change']}　·　"
                       f"{row['priority']}　·　{row['support']} 条差异来源　·　{row['reasons']}")
            st.markdown("**" + markdown_article_link(row["title"], row["link"]) + "**")
            if row.get("published"):
                pub = local_time(row["published"]) if row["precise"] else "时间精度不足"
                st.caption(f"发布 {pub}　·　采到 {local_time(row['observed'])}　·　日志写入 {local_time(row['logged'])}（北京）")
            st.text("关联报道 ID　" + row["thread"])
    st.download_button("导出筛选后的预警记录", json.dumps(entries, ensure_ascii=False, indent=2),
                       "alerts.json", mime="application/json", on_click="ignore")


def _us_statistics(calendar, end):
    latest = {}
    for slot in sorted(calendar, key=lambda s: s["expected"]):
        if slot.get("period") and slot["expected"] <= end:
            latest[slot["source"]] = slot
    if not latest:
        return
    st.subheader("美国宏观 · 统计期核验", anchor=False)
    if (not st.session_state.get("replay_as_of") and
            st.session_state.get("monitor_snapshot","最新") == "最新"):
        if st.button("只核验非农、CPI、PPI", key="verify_macro",
                     help="只请求免费统计接口，不重抓全部订阅，不会绕过接口配额或冷却。"):
            try:
                with st.spinner("等待正在执行的采集，核对最新可见统计序列…"):
                    result = fast_scan(macro_only=True)
            except Exception as exc:
                st.warning(f"核验未完成（{type(exc).__name__}），请检查是否正在采集。")
            else:
                if not result["feeds"]:
                    st.info("统计通道正在等待下次允许请求的时间；以下保留上次结果。")
                elif not result["ok"]:
                    st.warning("本轮未取得有效统计值，保留历史核验结果。")
                else:
                    st.session_state["macro_receipt"] = f"本次接通 {result['ok']}/{result['feeds']} 路，新增 {result['new_observations']} 条通道记录。"
                    st.rerun()
        receipt = st.session_state.pop("macro_receipt", "")
        if receipt:
            st.info(receipt)
    st.caption("月变动使用季调数据，同比使用未季调数据。BLS API 与圣路易斯联储 FRED 的统计源头均为 BLS，"
               "双通道核对不等于两份独立调查，也不代表取到了新闻稿。")
    for col, name in zip(st.columns(3), macro_data.INDICATORS, strict=True):
        slot = latest.get(name)
        if slot is None:
            col.caption(name + " · 近 30 天无登记发布")
            continue
        with col.container(border=True):
            st.markdown(f"**{slot['label']}**　{slot['period']}")
            data = slot["values"]
            if slot["state"] == "数值待核":
                st.warning("两路数值不同，可能处于修订或更新时间差。")
                for entry in data:
                    st.text(f"{entry['series']}：{entry['previous']} → {entry['level']}")
            elif data:
                st.write(data[0]["value"])
                if data[0]["supplement"]:
                    st.caption(data[0]["supplement"])
                st.caption("两路季调值一致" if len(data) == 2 else "单通道数据 · 等待复核")
            else:
                st.caption("尚无本期可计算序列")
            label = "已收到新闻稿" if slot["original"] else "未自动收到新闻稿"
            if slot.get("flash"):
                st.caption(f"快讯先报 {local_time(slot['flash'])} · 不作官方证据")
            st.caption(f"{label} · {slot['state']}" + (" · 迟到" if slot["late"] and slot["state"] != "迟报" else ""))
            if slot["observed"]:
                st.caption(f"计划 {local_time(slot['expected'])}　·　首次采到 {local_time(slot['observed'])}（北京）")
            st.markdown(" · ".join([markdown_article_link("BLS 原文地址", slot["original_url"])] + [
                markdown_article_link(m["series"], ("https://data.bls.gov/timeseries/" if m["provider"] == macro_data.BLS
                                                   else "https://fred.stlouisfed.org/series/") + m["series"])
                for m in data]))
            with st.expander("核验依据"):
                for m in data:
                    checked = local_time(slot["series_times"][m["provider"]])
                    st.text(f"{m['provider']} · {checked}\n{m['series']}：{m['previous']} → {m['level']}")
                st.text("新闻稿首次采到：" + local_time(slot["primary_at"]))
                st.text("预警首次记录：" + local_time(slot["detected"]))
    st.caption("上方数值为当时已采到的序列快照，可能含后续修订，不保证是初值。原文地址按发布日生成，链接存在不代表抓取成功。")


def _coverage(routes, calendar, end):
    if calendar:
        _us_statistics(calendar, end)
    st.subheader("重大财经发布核对", anchor=False)
    st.caption("对照已登记的官方日程，检查近 30 天与未来 35 天。新闻转述不能顶替指定机构的原件。"
               "已过计划时点 10 分钟仍未见原件则提示；只给日期的会议在当地日终判定。")
    if calendar is None:
        st.warning("日程不可读，无法核对漏报。")
    elif not calendar:
        st.info("此时点没有登记日程，不代表没有事件。")
    else:
        issues = [r for r in calendar if r["state"] in release_watch.GAPS]
        if issues:
            st.warning("需核对：" + "、".join(r["label"] for r in issues))
        upcoming = [r for r in calendar if r["state"] == "待发布" and r["timed"]]
        if upcoming:
            next_time = min(r["expected"] for r in upcoming)
            labels = "、".join(r["label"] for r in upcoming if r["expected"] == next_time)
            st.info(f"下一组定时发布：{local_time(next_time)} 北京时间　·　{labels}")
        checks = pd.DataFrame([{
            "发布项目": r["label"], "核对结果": r["state"] + (" · 迟到" if r["late"] and r["state"] != "迟报" else ""),
            "日程": local_time(r["expected"]) if r["timed"] else r["date"]+" 当地",
            "首次采到": local_time(r["observed"]), "首次预警": local_time(r["detected"]),
            "原件": "已见" if r["original"] else "—",
            "指定渠道": r["source"], "数据备源": " / ".join(r["channels"]) or "—",
            "依据": ui_helpers.article_url(r["link"]),
        } for r in calendar])
        st.dataframe(checks, hide_index=True, width="stretch",
                     column_config={"依据": st.column_config.LinkColumn("原件 / 日程", display_text="查阅")})
        st.caption("时间为北京。权威数据补位表示统计序列与目标月份匹配，原件缺失仍保留。日程可能修订；未见原件也可能是部署较晚、上游拒绝、改期或标题未匹配，"
                   "不是全市场事件漏报率。迟报按计划与入预警时间比较。")
        expired = {s["sources"][0] for s in release_watch.schedule()} - {
            s["sources"][0] for s in release_watch.schedule() if s["deadline"] >= end}
        if expired:
            st.caption("后续日程待补充：" + "、".join(sorted(expired)))
    st.subheader("逐路覆盖与时效", anchor=False)
    if routes.empty:
        st.info("暂无逐路观测。")
        return
    a,b,c,d = st.columns(4)
    a.metric("订阅总数", len(routes))
    b.metric("接入正常", int(routes.ok.sum()))
    c.metric("内容滞后", int(routes.state.eq("内容滞后").sum()))
    d.metric("巡检超期", int(routes.overdue.sum()))
    st.caption("按每路最近一次观测（非仅本轮）核对。超期指超过两倍目标间隔未查。机构低频公告单独设阈值。"
               "“可能滚出”表示新列表最旧时间晚于上次最新时间，提示检查缺口，不是确认丢失。")
    mode = st.radio("覆盖范围", ["全部订阅", "异常或超期", "重点快线", "机构原件"], horizontal=True)
    if mode == "异常或超期":
        routes = routes[routes.state.ne("正常") | routes.overdue]
    if mode == "重点快线":
        routes = routes[routes.cadence.le(180)]
    if mode == "机构原件":
        routes = routes[routes.channel.eq("official")]
    routes = routes.sort_values(["ok","overdue","cadence","source"], ascending=[True,False,True,True]).copy()
    for name in ("checked","newest"):
        routes[name] = routes[name].map(local_time)
    routes["age_hours"] = pd.to_numeric(routes.age_hours, errors="coerce").round(1)
    labels = dict(source="订阅",ticker="代码",state="状态",cadence="目标间隔 / 秒",checked="最近检查",
                  newest="最新条目",age_hours="距发布 / 小时",publisher="渠道归属")
    st.dataframe(routes[list(labels)].rename(columns=labels), hide_index=True, width="stretch")


def _propagation(groups, events, end, hours):
    topics = sorted({tag for values in events.actions for tag in values})
    selected = st.multiselect("选择议题追踪传播 · 留空为全部", topics, placeholder="全部议题")
    if selected:
        events = events[events.actions.map(lambda v: bool(set(selected).intersection(v)))]
    timeline, sources, late, invalid = propagation(groups, events, end, hours)
    covered = int(timeline.published.sum())
    if not covered:
        st.info("没有可比的发布与采集时间。")
        return
    a, b, c, d = st.columns(4)
    a.metric("可比报道", f"{covered:,}")
    b.metric("晚于发布 1 小时入库", f"{late/covered:.0%}")
    c.metric("前三发布方占比", f"{sum(n for _, n in sources.most_common(3))/sum(sources.values()):.0%}"
             if sources else "—")
    d.metric("负向标题占已评分", f"{events.negative.sum()/events.scored.sum():.0%}" if events.scored.sum() else "—")
    chart = go.Figure()
    labels = timeline.stamp.dt.tz_convert("Asia/Shanghai").dt.strftime("%m/%d %H:%M:%S")
    for field, label, color in (("published", "报道发布", "#17988C"), ("arrived", "首见入库", "#DD9147"),
                                 ("threads", "活跃事件", "#8694D8")):
        chart.add_trace(go.Scatter(x=labels, y=timeline[field], mode="lines+markers", name=label,
                                   line=dict(color=color, width=2.5), marker=dict(size=5)))
    chart.update_layout(height=325, margin=dict(l=0,r=8,b=10,t=10), legend=dict(orientation="h"),
                        hovermode="x unified", xaxis=dict(type="category", tickmode="array",
                        tickvals=labels.iloc[3::4], ticktext=labels.iloc[3::4].str[:-3]), yaxis=dict(rangemode="tozero"))
    apply_chart_theme(chart)
    st.plotly_chart(chart, width="stretch", theme=None, config={"displayModeBar": False})
    st.caption(f"同一批可见报道，比较发布时间与首次入库时间。每格 {hours * 2.5:g} 分钟，横轴为区间终点（北京）。"
               f"排除 {invalid} 条异常时间；零仅表示没有观测到。集中度按可识别署名分摊，负向按事件内去重标题计。")
    st.markdown("#### 议题与渠道")
    rows = []
    for name in (selected or topics):
        active = events[events.actions.map(lambda v: name in v)]
        if active.empty:
            continue
        rows.append({"议题": name, "事件": len(active), "报道": int(active.reports.sum()),
                     "差异来源 ≥2": int(active.support.ge(2).sum()), "P1": int(active.priority.eq("P1").sum()),
                     **{label: int(active.channels.map(lambda v: code in v).sum()) for code, label in CHANNELS.items()}})
    if rows:
        st.dataframe(pd.DataFrame(rows).sort_values("事件", ascending=False), hide_index=True, width="stretch")
        st.caption("同一事件在每个触达渠道只记一次。聚合订阅是入口，不是额外发布方；没有社交平台阅读量或转发量。")


def _changes(groups, end, hours):
    field = st.radio("分析维度", list(DIMS), format_func=DIMS.get, horizontal=True, key="shift_by")
    result = shifts(groups, end, hours, field)
    if result.empty:
        st.info("当前窗口未识别到这个维度的线索。")
        return
    spikes = result[result.spike]
    if not spikes.empty:
        st.warning("占比异动：" + "、".join(_label(field, s) for s in spikes.value))
    if result.baseline.isna().all():
        st.info("可比窗口不足，暂不判断异动。缺失覆盖不按 0 处理。")
    st.caption("分母为当前窗口的事件数。一个事件可提及多个标签，占比之和可能超过 100%。地区是标题提及地，不是事发地。")
    result["value"] = result.value.map(lambda v: _label(field, v))
    top = result.head(12).iloc[::-1]
    chart = go.Figure(go.Bar(x=top.share * 100, y=top.value, orientation="h", name="本期占比",
                             marker_color=["#D77635" if spike else "#17988C" for spike in top.spike],
                             customdata=top["count"], hovertemplate="%{y} · %{customdata} 起 · %{x:.1f}%<extra></extra>"))
    if top.baseline.notna().any():
        chart.add_trace(go.Scatter(x=top.baseline * 100, y=top.value, mode="markers", name="历史中位",
                                   marker=dict(symbol="diamond", size=10, color="#DC9946"),
                                   hovertemplate="%{y} · %{x:.1f}%<extra></extra>"))
    chart.update_layout(height=max(200, len(top)*32 + 68), margin=dict(l=0, r=15, b=8, t=8),
                        legend=dict(orientation="h"), xaxis=dict(ticksuffix="%"), yaxis=dict(automargin=True))
    apply_chart_theme(chart)
    st.plotly_chart(chart, width="stretch", theme=None, config={"displayModeBar": False})
    table = result.rename(columns=dict(value=DIMS[field], count="事件数", share="当前占比",
                                       baseline="历史中位", windows="可比窗口", spike="异动"))
    for key in ("当前占比", "历史中位"):
        table[key] = table[key].map(lambda v: f"{v:.1%}" if pd.notna(v) else "—")
    st.dataframe(table, hide_index=True, width="stretch")
    st.caption("对照前 7 个等长窗口（最长回看 30 天），每窗 ≥10 起，订阅集合相似度 ≥60%，至少 3 窗。"
               "触发需历史出现、本期 ≥4 起、占比至少翻倍且高出 ≥2 个百分点和 4.45 倍中位绝对偏差。")


def _published_label(row):
    value = local_time(row["published_at"])
    if row["time_parse_error"] == "precision: scheduled release":
        return value + " 计划发布（非渠道更新时间）"
    if row["time_parse_error"] == "precision: date only":
        return value[:5] + " 发布（仅日期）"
    if row["time_parse_error"]:
        return value + "（估计时间）"
    return value + " 发布"


def _timeline(event, groups, end, hours):
    key = event["key"]
    history = groups[key]
    rows = sorted(history, key=lambda r: r["published_at"], reverse=True)
    st.markdown("#### 事件档案")
    st.caption(f"最早发布 {local_time(event['first'])}　首次采到 {local_time(event['observed'])}　"
               f"最近发布 {local_time(event['latest'])}　·　北京时间")
    st.write(f"窗口内 {event['reports']} 篇 / {event['versions']} 种标题 / {len(event['families'])} 家署名发布方 / "
             f"{event['support']} 条差异来源。近 6 小时 {event['recent']} 条差异来源。")
    if event["support"] < 2 and not event["primary"]:
        st.caption("缺少可区分的第二来源。可查看下方关联线索，不要把转载当作交叉核实。")
    if event["scored"]:
        st.caption(f"已评分标题 {event['scored']} 种，明显负向 {event['negative']} 种（分值 ≤ −0.35）。"
                   "这是新闻措辞，不是公众意见比例。")
    st.download_button("导出事件档案", json.dumps(dossier(event, history, end, hours), ensure_ascii=False, indent=2),
                       file_name="event-" + event["fingerprint"][:12] + ".json", mime="application/json",
                       icon=":material/download:", key="export_event", on_click="ignore")
    st.markdown("##### 报道时间线")
    st.caption("按发布时间倒序，包含同一线索此前的报道。阶段和地区来自标题匹配，关联可能有误。")
    offset = 0
    if len(rows) > 10:
        page = st.number_input("时间线页码", min_value=1, max_value=(len(rows)+9)//10,
                               key="timeline_" + event["fingerprint"])
        offset = (page-1)*10
    for row in rows[offset:offset+10]:
        note = " · 窗口外背景" if row["article_id"] not in event["ids"] else ""
        st.caption(f"{_published_label(row)}　·　{local_time(row['collected_at'])} 采到　·　"
                   f"{row['phase']}　·　{row['basis']}{note}")
        st.markdown("**" + markdown_article_link(row["title"], row["url"]) + "**")
        st.text((row["publisher"] or row["source"] or "未知发布方") + "　/　" + row["source"])
        if row["summary"] and row["summary"].casefold() != row["title"].casefold():
            st.text(row["summary"][:360] + ("…" if len(row["summary"]) > 360 else ""))
        tags = [f"{k}：{v}" for k, v in row["triggers"].items()]
        if row["places"]:
            tags.append("提及 " + "、".join(row["places"]))
        if row["tone"] is not None:
            tags.append(f"{row['sentiment_engine']} {row['tone']:+.2f}")
        if row["risk"] > 0:
            tags.append(f"存档风险 {row['risk']:.0f} / 100　" + " · ".join(row["risks"]))
        if row["time_parse_error"]:
            tags.append("时间精度不足，不计入延迟")
        if tags:
            st.text("　·　".join(tags))
        st.divider()
    nearby = related(groups, key)
    if nearby:
        st.markdown("##### 可能相关 · 不计入本事件")
        for _, _, report, clue in nearby:
            st.markdown(markdown_article_link(report["title"], report["url"]))
            st.text(local_time(report["published_at"]) + "　·　" + clue)


def _queue(events, groups, source, end, hours):
    state = reader_state()
    namespace = f"finance:reviewed:{source}"
    watch = f"finance:monitor:{source}"
    reviewed = state.get(namespace, {})
    left, right, button = st.columns([2, 1.3, 0.9], vertical_alignment="bottom")
    prefs = state.get(watch, {})
    query = left.text_input("关注词 · 逗号分隔，任一命中", value=prefs.get("include", ""),
                            placeholder="公司、主题、股票代码或事件 ID", key="watch_" + source)
    excluded = right.text_input("排除词", value=prefs.get("exclude", ""), placeholder="可留空", key="blocked_" + source)
    if button.button("保存关注", width="stretch", icon=":material/bookmark_add:"):
        remember(watch, "include", query.strip())
        remember(watch, "exclude", excluded.strip())
        st.toast("已保存关注词与排除词")
    focus = st.radio("队列", ["全部", "重大线索", "待核预警", "本轮变化", "最新", "多源", "机构公告", "含更正", "已复核"],
                     horizontal=True, label_visibility="collapsed", key="triage")
    filters = {}
    with st.expander("组合筛选 · 同一篇报道须满足各维度"):
        columns = st.columns(2)
        for i, field in enumerate(DIMS):
            options = sorted({s for values in events[field] for s in values})
            filters[field] = columns[i % 2].multiselect(DIMS[field], options, key="filter_" + field,
                                                        format_func=lambda v, f=field: _label(f, v))
    reviewed_mask = events.key.map(reviewed).eq(events.fingerprint)
    selections = {
        "重大线索": events.major,
        "待核预警": events.priority.ne("P3") & ~reviewed_mask, "多源": events.support.ge(2),
        "本轮变化": events.change.ne(""),
        "机构公告": events.primary, "已复核": reviewed_mask, "含更正": events.reasons.map(lambda v: "含否认或更正" in v),
    }
    data = events[selections[focus]] if focus in selections else events
    if focus in {"最新", "本轮变化"}:
        data = data.sort_values("latest", ascending=False, kind="stable")
    if query or excluded or any(filters.values()):
        data = data.loc[[matches(groups[k], ids, query, excluded, filters)
                         for k, ids in zip(data.key, data.ids, strict=True)]]
    if data.empty:
        st.info("没有匹配事件。可清除关注词、放宽筛选或延长时间窗口。" +
                ("本轮变化需至少两轮采集。" if focus == "本轮变化" else ""))
        return
    page_count = (len(data)+7)//8
    context = (source, hours, focus, query, excluded, str(filters), st.session_state.get("replay_as_of"),
               st.session_state.get("monitor_snapshot"))
    if context != st.session_state.get("queue_context") or st.session_state.get("monitor_page", 1) > page_count:
        st.session_state["queue_context"] = context
        st.session_state["monitor_page"] = 1
    rail, detail = st.columns([1.07, 1], gap="large")
    with rail:
        order = "按最近发布时间排序" if focus in {"最新", "本轮变化"} else "按核查优先级、多源扩散、风险、时间排序"
        st.caption(f"{len(data):,} 起匹配　·　{order}")
        if page_count > 1:
            st.number_input(f"事件页码 / {page_count}", 1, page_count, key="monitor_page")
        offset = (st.session_state["monitor_page"]-1)*8
        window = data.iloc[offset:offset+8].to_dict("records")
        selected = st.session_state.get("dossier")
        if selected not in {r["key"] for r in window}:
            selected = window[0]["key"]
        for event in window:
            key = event["key"]
            p = event["priority"]
            done = reviewed.get(key) == event["fingerprint"]
            tags = " · ".join(event["actions"][:3]) or "其他报道"
            with st.container(border=True, key=f"case_{offset}_{event['fingerprint'][:16]}"):
                st.html(f'<div class="case-meta"><b class="level-{p}">{p}　{LEVELS[p]}</b>　'
                        f'{local_time(event["latest"])}　·　{event["reports"]} 篇　·　'
                        f'{event["support"]} 差异来源{"　✓ 已核" if done else ""}</div>')
                st.html(f'<div class="case-title">{escape(event["title"])}</div>')
                st.caption(" · ".join(v for v in (event["change"], tags, " · ".join(event["reasons"]) or event["phase"]) if v))
                if st.button("当前档案" if selected == key else "查看档案", key="case_open_" + key,
                             disabled=selected == key, type="secondary", icon=":material/arrow_forward:"):
                    st.session_state["dossier"] = key
                    st.rerun()
    with detail:
        event = next(e for e in window if e["key"] == selected)
        reviewed_now = reviewed.get(selected) == event["fingerprint"]
        with st.container(border=True):
            st.markdown("#### " + markdown_article_link(event["title"], event["url"]))
            st.caption(f"{event['priority']} {LEVELS[event['priority']]}　·　"
                       + (" · ".join(event["reasons"]) or event["phase"]))
            if st.button("撤回复核" if reviewed_now else "标为已复核", key="review_event", icon=":material/check_circle:"):
                remember(namespace, selected, "" if reviewed_now else event["fingerprint"])
                st.rerun()
            _timeline(event, groups, end, hours)


def render():
    source, end, merged, poll, health, routes, calendar = _inputs()
    st.markdown(f'<div class="desk-kicker">MARKET INTELLIGENCE　/　{end.tz_convert("Asia/Shanghai"):%Y.%m.%d　%H:%M}　北京时间</div>',
                unsafe_allow_html=True)
    title, window = st.columns([1.6, 1], vertical_alignment="center")
    title.title("财经舆情监测")
    hours = window.selectbox("监测窗口", [24, 1, 6, 72, 168], format_func=lambda n: f"最近 {n} 小时" if n < 72 else f"最近 {n//24} 天",
                             label_visibility="collapsed", key="monitor_hours")
    if poll:
        count = int(health.ok.sum())
        stamp = local_time(poll["finished"])
        st.caption(f"最近采集 {stamp}　·　本轮接通 {count}/{len(health)} 路　·　"
                   f"{len(health)-count} 路异常或冷却　·　财经 {health.kept.sum():,} 条（未去重）"
                   f"　·　排除范围外 {health.filtered.sum():,} 条")
        if not count or count < 0.8 * len(health) or end - pd.Timestamp(poll["finished"]) > pd.Timedelta(hours=8):
            st.warning("采集覆盖不足或时间过旧，声量变化可能受断源影响，请查看采集质量。")
        if poll.get("alerts") == "failed":
            st.error("本轮预警写入未完成，采集记录已保留。下一次有效扫描将重查。")
        if not routes.empty:
            gaps = sum(1 for r in calendar or [] if r["state"] in release_watch.GAPS)
            backups = sum(1 for r in calendar or [] if r["state"] == "权威数据补位")
            overdue = int((routes.cadence.le(180) & routes.overdue).sum())
            stale = int(routes.state.eq("内容滞后").sum())
            if gaps or overdue or stale or backups:
                st.caption(f"待核对 {gaps} 项　·　权威数据补位 {backups} 项　·　重点巡检超期 {overdue} 路"
                           f"　·　内容滞后 {stale} 路　→　覆盖核对")
    elif source == REAL_DATA_LABEL:
        st.caption("未记录本时点的逐路状态。可使用「快速采集」建立来源基线。")
    views = ["事件队列", "传播分析", "维度异动", "采集质量"]
    if source == REAL_DATA_LABEL:
        views.insert(1, "预警记录")
        views.insert(2, "覆盖核对")
    view = st.radio("工作区", views, horizontal=True, label_visibility="collapsed",
                    key="monitor_view")
    if view == "预警记录":
        _alerts(end, hours)
        return
    if view == "覆盖核对":
        _coverage(routes, calendar, end)
        return
    frame = merged[merged.published_at.gt(end - pd.Timedelta(hours=hours))] if not merged.empty else merged
    if view == "采集质量":
        _quality(frame, health, poll, end, merged)
        return
    if frame.empty:
        st.info("当前发布窗口没有可见报道。可延长窗口、切换历史时点或查看采集质量。无数据不代表没有风险。")
        return
    with st.spinner("归并报道与追踪事件…"):
        groups = _threads(merged)
        previous = pd.Timestamp(poll["previous"]) if poll.get("previous") else None
        events = situations(groups, end, hours, previous)
    with st.container(key="monitor_metrics"):
        a, b, c, d = st.columns(4)
        a.metric("窗口报道", f"{len(frame):,}")
        b.metric("事件线索", f"{len(events):,}")
        c.metric("优先核查 P1", f"{events.priority.eq('P1').sum():,}")
        d.metric("多源事件", f"{events.support.ge(2).sum():,}")
    with st.expander(f"全窗口含 {(~frame.scored).sum():,} 篇未评分线索　·　优先级与覆盖说明"):
        st.write("仅监测金融市场、宏观政策、公司经营与投融资。一般社会、科技或产品新闻须有明确财经影响才纳入。")
        st.write("P1：央行决议、关键数据、交易中断等重大财经线索来自机构原件或有多源支持，且未见否认。"
                 "P2：重大单源首报、待核说法、多源争议或扩散。P3：一般观察及已列复牌安排。"
                 "预警日志另查 14 天内的迟到原件，三项美国宏观数据回查 30 天。分级只决定核查顺序。")
        st.write("按发布时间统计，剔除截止后才采到的报道。档案另列窗口前背景，出现新报道会重新待核。"
                 "差异来源要求不同发布方、标题和链接，不代表独立信源或事实已核实。"
                 "无署名聚合订阅不作为独立证据。财经规则支持中英文；未评分不等于中性。"
                 "监测的是可见公开信息，不是全网民意。")
    if view == "维度异动":
        _changes(groups, end, hours)
    elif view == "传播分析":
        _propagation(groups, events, end, hours)
    else:
        if previous is not None:
            st.caption(f"自 {local_time(previous)} 上次有效采集以来："
                       f"{events.change.eq('新发现').sum()} 起新发现，{events.change.eq('有跟进').sum()} 起有跟进。")
        _queue(events, groups, source, end, hours)
