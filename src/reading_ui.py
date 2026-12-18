"""Reading surface: human-facing labels, actions and report provenance."""
import json
import os
from html import escape

import pandas as pd
import streamlit as st

from src.config import LAB_DIR, SECTORS
from src.reader import read_state, reading_queue, save_item, story_excerpt
from src.ui_helpers import markdown_article_link, sector_balance_chart


SECTOR_NAMES = dict(zip(SECTORS, [
    "科技", "通信服务", "可选消费", "必需消费", "金融", "医疗健康", "工业", "能源", "公用事业", "房地产", "原材料",
], strict=True))
SECTOR_NAMES["Unmapped"] = "宏观与其他"


METRIC_NAMES = dict(optimism="乐观度", fear="恐惧度", uncertainty="不确定性",
                    attention="关注度", disagreement="分歧度", risk_intensity="风险强度")


def local_time(stamp):
    value = pd.to_datetime(stamp, utc=True, errors="coerce")
    return "—" if pd.isna(value) else value.tz_convert("Asia/Shanghai").strftime("%m/%d %H:%M")


def local_mode():
    return os.environ.get("DASHBOARD_LOCAL") == "1"


def reader_state():
    if local_mode():
        return read_state()
    return st.session_state.setdefault("private_reader", {})


def remember(namespace, item, value):
    if local_mode():
        save_item(namespace, item, value)
    else:
        items = reader_state().setdefault(namespace, {})
        if value:
            items[item] = value
        else:
            items.pop(item, None)


def display_status():
    try:
        last = json.loads((LAB_DIR / "last_scan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    latest = local_time(last.get("finished"))
    if last.get("status") != "ok":
        st.sidebar.warning(f"{latest} 扫描未完全成功，请核对数据时间和模型。")
    if "alert_changes" in last and last["alert_changes"] is None:
        st.sidebar.warning("最近完整采集的预警日志未完成。")
    if last.get("feed_count"):
        st.sidebar.caption(
            f"完整扫描 {latest} 北京时间  ·  订阅 {last['successful_feed_count']}/{last['feed_count']} "
            f"·  新增 {last['new_record_count']} 篇"
        )


def render_signals(sectors):
    covered = sectors[sectors.article_count.gt(0)]
    if covered.empty:
        st.info("本时段无已映射行业报道。")
        return
    balance = covered.optimism - covered.fear
    st.markdown("#### 板块情绪差")
    st.caption("近 24 小时 · 乐观度 − 恐惧度（分），不是股价涨跌")
    chart = sector_balance_chart(covered)
    names = [SECTOR_NAMES.get(s, s) for s in chart.data[0].y]
    chart.update_yaxes(tickmode="array", tickvals=list(chart.data[0].y), ticktext=names, tickfont_size=12)
    chart.update_layout(margin=dict(l=2, r=24, t=2, b=2), height=300)
    st.plotly_chart(chart, width="stretch", theme=None, config={"displayModeBar": False})
    st.caption(f"{int((balance > 0).sum())} 个板块乐观度更高，{int((balance < 0).sum())} 个恐惧度更高。悬停查看样本量。")
    labels = covered.sort_values("risk_intensity", ascending=False).sector.tolist()
    choice = st.selectbox("按风险强度查看板块", labels, format_func=lambda x: SECTOR_NAMES.get(x, x))
    if st.button("查看板块证据", icon=":material/arrow_forward:", width="stretch"):
        st.session_state["inspect_request"] = (choice, 1)
        st.switch_page("pages/3_Sector_Detail.py")


def turn_page(offset):
    st.session_state["read_page"] = st.session_state.get("read_page", 1) + offset


def render_queue(df, source, end):
    state = reader_state()
    seen_key, saved_key = f"seen:{source}", f"saved:{source}"
    seen, saved = state.get(seen_key, {}), state.get(saved_key, {})
    scope, topics = st.columns([1, 1.5])
    hours = scope.selectbox("时间范围", [24, 6, 48, 168, 720],
                            format_func=lambda h: f"近 {h} 小时" if h < 72 else f"近 {h // 24} 天",
                            label_visibility="collapsed")
    default = [s for s in state.get("watch", {}) if s in SECTOR_NAMES]
    watch = topics.multiselect("关注板块", list(SECTOR_NAMES), default=default,
                               format_func=SECTOR_NAMES.get, placeholder="全部板块", label_visibility="collapsed",
                               key="reader_watch")
    if set(watch) != set(default):
        for name in set(watch) ^ set(default):
            remember("watch", name, "1" if name in watch else "")
    mode = st.radio("阅读顺序", ["综合", "最新", "多源", "风险", "未读", "收藏"],
                    horizontal=True, label_visibility="collapsed")
    events = reading_queue(df, end, hours=hours, sectors=watch, mode=mode, seen=seen, saved=saved)
    if events.empty:
        st.info("当前筛选下没有事件。可延长时间范围、清空板块或切换阅读顺序。")
        return
    page_size = 6
    pages = (len(events) + page_size - 1) // page_size
    context = (source, hours, tuple(watch), mode, st.session_state.get("replay_as_of"))
    if context != st.session_state.get("read_context"):
        st.session_state["read_context"] = context
        st.session_state.pop("read_page", None)
    if st.session_state.get("read_page", 1) > pages:
        st.session_state["read_page"] = 1
    start = (st.session_state.get("read_page", 1) - 1) * page_size
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        st.caption(f"{len(events):,} 个事件　·　第 {start // page_size + 1} / {pages} 页")
        if pages > 1:
            st.button("上一页", key="prev", disabled=start == 0, on_click=turn_page, args=(-1,))
            st.button("下一页", key="next", disabled=start + page_size >= len(events), on_click=turn_page, args=(1,))
    for rank, row in enumerate(events.iloc[start:start+page_size].to_dict("records"), start + 1):
        event = row["event_id"]
        sector = SECTOR_NAMES.get(row["sector"], row["sector"])
        sentiment = row["sentiment_score"]
        probabilities = {"中性": row["p_neutral"], "正向": row["p_positive"], "负向": row["p_negative"]}
        tone = max(probabilities, key=probabilities.get)
        color = {"正向": "green", "负向": "orange", "中性": "gray"}[tone]
        with st.container(border=True, key=f"story_{rank}"):
            st.markdown(f"**{rank:02}　{sector}**　:{color}[{tone} {sentiment:+.2f}]"
                        + ("　:orange[风险线索]" if row["risk_intensity"] >= 60 else "")
                        + ("　:gray[已读]" if event in seen else ""))
            st.markdown(f"#### {markdown_article_link(row['title'], row['url'])}")
            publisher = row["publisher"] if pd.notna(row["publisher"]) and row["publisher"] else row["source"]
            st.caption(f"{escape(str(publisher))}  ·  {local_time(row['published_at'])} 北京时间"
                       f"  ·  {row['event_article_count']} 篇报道")
            excerpt = story_excerpt(row)
            if excerpt:
                st.text(excerpt)
            elif row["event_article_count"] > 1:
                other = next((item for item in row["event_articles"]
                              if item["article_id"] != row["article_id"] and
                              item["title"].split(" - ")[0] != row["title"].split(" - ")[0]), None)
                if other:
                    st.caption("另一篇报道 · " + markdown_article_link(other["title"], other["url"]))
            if row["source_count"] > 1 and row["event_article_count"] > 1:
                st.caption(f"多源报道 · {row['source_count']} 个发布方或订阅名，不代表独立核实")
            with st.container(horizontal=True, gap="small"):
                st.button("取消已读" if event in seen else "标为已读", key=f"read_{event}",
                          icon=":material/check:", on_click=remember,
                          args=(seen_key, event, "" if event in seen else "1"))
                st.button("取消收藏" if event in saved else "收藏", key=f"save_{event}",
                          icon=":material/bookmark:", on_click=remember,
                          args=(saved_key, event, "" if event in saved else "1"))
                with st.popover("依据与来源"):
                    st.caption(f"情绪引擎：{row['sentiment_engine']} · 风险强度 {row['risk_intensity']:.1f}/100")
                    st.caption("标签取最高概率类别，带符号分数为正向减负向。不是行情涨跌概率。")
                    st.caption(" · ".join(f"{label} {p:.0%}" for label, p in probabilities.items()))
                    for key in ("risk_evidence", "evidence_sentence"):
                        value = row.get(key)
                        if pd.notna(value) and str(value).strip():
                            st.text(str(value))
                    for item in row["event_articles"]:
                        st.markdown(f"- {markdown_article_link(item['title'], item['url'])}")
    if pages > 1:
        st.number_input("跳到页码", 1, pages, key="read_page", width=180)
