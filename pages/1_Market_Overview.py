import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.aggregation import event_keys, market_from_sectors, sector_metrics
from src.brief_builder import day_comparison, prior_observation
from src.brief_generator import read_brief_as_of, read_latest_brief
from src.config import (
    ATTENTION_MIN_HISTORY_DAYS,
    PIPELINE_REVISION,
    SECTORS,
    DRIVER_MIN_EVENTS,
    DRIVER_WINDOW_HOURS,
    EVENT_COVERAGE_BOOST,
    METRIC_COLUMNS,
    METRIC_LABELS,
    WORKING_SET_DAYS,
)
from src.driver_analysis import top_driver_articles
from src.reading_ui import SECTOR_NAMES, METRIC_NAMES, local_time, render_queue, render_signals
from src.rss_sources import distinct_value_count
from src.ui_helpers import (
    apply_radar_theme,
    load_selected_articles,
    markdown_article_link,
    render_sector_heatmap,
)


def render_radar(scores: dict[str, float], title: str) -> None:
    labels = [f"{METRIC_LABELS[key]}<br><b>{value:.1f}</b>" for key, value in scores.items()]
    values = [float(scores.get(column, 0)) for column in scores]
    values_closed = values + values[:1]
    labels_closed = labels + labels[:1]
    fig = go.Figure(
        data=[
            go.Scatterpolar(
                r=values_closed,
                theta=labels_closed,
                fill="toself",
                name="Market-level metrics",
                mode="lines+markers",
                hovertemplate="%{theta}<extra></extra>",
                line=dict(color="#388fba", width=2),
                fillcolor="rgba(56,143,186,0.22)",
                marker=dict(size=6),
            )
        ]
    )
    apply_radar_theme(fig, title, height=340)
    st.plotly_chart(fig, width="stretch", theme=None)


def fmt_time(value: object) -> str:
    if value is None or pd.isna(value):
        return "N/A"
    return pd.Timestamp(value).strftime("%Y-%m-%d %H:%M UTC")


def render_driver_events(drivers: pd.DataFrame) -> None:
    if drivers.empty:
        st.info("No driver events to show in the current window.")
        return

    for rank, row in enumerate(drivers.to_dict("records"), start=1):
        with st.container(border=True):
            st.markdown(
                f"##### {rank}. {markdown_article_link(row.get('title'), row.get('url'))}"
            )
            source_count = int(float(row.get("source_count", 0) or 0))
            article_count = int(float(row.get("event_article_count", 1) or 1))
            impact = row["impact_article"]
            boosted = row["coverage_boost_applied"]
            labels = [str(row["sector"]), fmt_time(row["published_at"]),
                      f"Impact {row['driver_score']:.1f}", f"Sentiment {row['sentiment_score']:+.2f}",
                      f"{source_count} publisher{'s' if source_count != 1 else ''}"]
            if row["macro_guaranteed"]:
                labels.append("Macro slot")
            st.caption(" · ".join(labels))
            if impact["article_id"] != row["article_id"]:
                st.markdown(f"**Highest impact:** {markdown_article_link(impact['title'], impact['url'])}")
            st.write(row["driver_reason"])
            for name, field in (("Evidence", "evidence_sentence"), ("Risk evidence", "risk_evidence")):
                value = impact.get(field)
                if pd.notna(value) and str(value).strip():
                    if field == "risk_evidence" and str(value) == str(impact.get("evidence_sentence")):
                        continue
                    st.caption(f"{name} · {value}")

            with st.expander(f"Score breakdown · {article_count} report{'s' if article_count != 1 else ''}"):
                st.caption("Headline and sentiment use the highest-weight report. Impact uses the "
                           "highest-scoring report in this window, not the sum of reprints.")
                parts = impact["driver_points"]
                st.write(" + ".join(f"{label} {points:.2f}" for label, points in parts.items()))
                boost = EVENT_COVERAGE_BOOST if boosted else 1.0
                st.markdown(f"**{impact['driver_score']:.2f} × {boost:.2f} = {row['driver_score']:.2f}**")
                st.caption("40% risk · 25% absolute sentiment · 20% uncertainty · 15% relative weight. "
                           f"At least three publishers: ×{EVENT_COVERAGE_BOOST:.2f}.")
                for article in row["event_articles"]:
                    outlet = article.get("publisher")
                    if pd.isna(outlet) or not outlet:
                        outlet = article.get("source")
                    st.markdown(
                        f"- {markdown_article_link(article['title'], article['url'])} · "
                        f"{outlet} · {fmt_time(article['published_at'])} · {article['driver_score']:.1f} pts"
                    )

df, source_mode = load_selected_articles()
end = pd.Timestamp(df.attrs["as_of"])
current_day = day_comparison(df, source_mode, end)
daily = current_day["sectors"]
mapped = daily[daily.article_count.gt(0)]
coverage = current_day["coverage"]
sector_df = sector_metrics(df, data_source=source_mode)
sector_df = sector_df[sector_df["article_count"].gt(0)]
engines = df.sentiment_engine.fillna("unknown").replace("", "unknown").value_counts()
engine = "FinBERT" if set(engines.index) == {"finbert"} else "采集存档"
stamp = local_time(df.collected_at.max())
st.markdown(f'<div class="desk-kicker">MARKET DESK　/　{end.tz_convert("Asia/Shanghai"):%Y.%m.%d}　'
            f' ·　{engine}　 ·　最近采集 {stamp} 北京时间</div>', unsafe_allow_html=True)
st.title("财经速读")
if df.attrs.get("scoring_view") == "archive-fallback":
    st.warning("FinBERT 尚未覆盖全部输入，当前整页使用原始存档，不混合两次推理。")
if not mapped.empty:
    supported = mapped[mapped.event_count.ge(3)]
    lead = mapped.sort_values("event_count", ascending=False).iloc[0]
    sentence = (f"近 24 小时，**{SECTOR_NAMES[lead.sector]}** 板块的独立事件最多"
                f"（{int(lead.event_count)} 起）。")
    if not supported.empty and supported.risk_intensity.max() > 0:
        risk = supported.loc[supported.risk_intensity.idxmax()]
        sentence += (f"在至少 3 起事件的板块中，**{SECTOR_NAMES[risk.sector]}** 的风险强度最高"
                     f"（{risk.risk_intensity:.1f} / 100）。")
    st.markdown(sentence)
with st.container(key="coverage"):
    cols = st.columns(4)
    for slot, label, value in zip(cols, ["新闻 · 24h", "独立事件", "发布方", "覆盖板块"],
                                  [f"{len(current_day['articles']):,}", f"{coverage['event_count_24h']:,}",
                                   f"{coverage['publisher_count_24h']:,}", f"{len(mapped)} / {len(SECTORS)}"], strict=True):
        slot.metric(label, value, border=True)

desk, brief_tab, analytics, drivers_tab = st.tabs(["要闻速读", "每日简报", "市场指标", "事件归因"])
with desk:
    with st.container(key="desk"):
        main, side = st.columns([1.65, 1], gap="medium")
        with side:
            render_signals(daily)
            with st.expander("这些分数代表什么？"):
                st.write("情绪来自新闻措辞，不是实际行情。综合排序先按事件去重，再结合报道时效、风险、情绪幅度和来源数；每轮每个板块最多两条。")
                st.caption(f"30 天：{len(df):,} 篇 · {event_keys(df).nunique():,} 个事件 · "
                           f"{distinct_value_count(df.publisher, df.source)} 个发布方（缺失时用订阅名）。")
                st.caption("推理来源：" + " · ".join(f"{k} {v}" for k, v in engines.items()))
        with main:
            render_queue(df, source_mode, end)

with brief_tab, st.container(key="brief-paper"):
    replaying = bool(st.session_state.get("replay_as_of"))
    brief = read_brief_as_of(source_mode, end) if replaying else read_latest_brief(source_mode)
    meta = brief["metadata"]
    cutoff = pd.to_datetime(meta.get("data_window_end"), utc=True, errors="coerce")
    if brief.get("unreadable"):
        st.warning("The saved brief could not be read. Article scores remain available.")
    elif replaying and not brief["content"]:
        st.caption("No saved brief at this cutoff. Later briefs are hidden during replay.")
    elif brief["content"]:
        current = (
            not replaying and meta.get("pipeline_revision") == PIPELINE_REVISION and pd.notna(cutoff)
            and pd.Timedelta(0) <= end - cutoff < pd.Timedelta(days=1)
        )
        heading = "Daily Market Brief" if current else "Archived Market Brief"
        attribution = meta.get("model_id") or meta.get("summary_source") or "Unknown source"
        with st.expander(f"{heading} · {fmt_time(cutoff)} · {attribution}", expanded=True):
            st.caption(
                f"{source_mode} · {meta.get('summary_source', 'Rule template')} {meta.get('model_id', '')} · "
                f"Generated: {meta.get('generated_at_local', meta.get('generated_at', 'unknown'))}"
            )
            if not current:
                st.warning("Saved brief, not a new analysis. Check its window and scoring revision before comparing.")
            if meta.get("fallback_reason") == "missing_api_key":
                st.caption("No API key was configured when this brief was created. It uses the local rule template.")
            st.caption("原稿按生成时数据编写，与当前滚动窗口可能不同。生成时情绪口径：" + meta.get("scoring_view", "采集存档"))
            st.download_button("下载原文", brief["content"], file_name=f"market-{meta.get('brief_date', 'brief')}.md")
            st.markdown(brief["content"])
    else:
        st.caption("该来源暂无简报。手动生成需要 OpenAI API 密钥。")

with analytics:
    st.subheader("24 小时 · 市场读数")
    prior = prior_observation(df, end)
    compare_collection = False
    if prior is not None and prior < end - pd.Timedelta(days=1):
        compare_collection = st.toggle(
            f"对比更早一期：{local_time(prior)} 北京时间",
            help="Off: use the immediately preceding 24 hours. On: compare two separate 24-hour "
                 "windows. This is not a daily change and does not affect saved briefs.",
        )
    day = day_comparison(df, source_mode, end, baseline_end=prior) if compare_collection else current_day
    coverage = day["coverage"]
    summary = (
        f"{len(day['articles']):,} articles · {coverage['event_count_24h']:,} events · "
        f"{coverage['publisher_count_24h']:,} publishers"
    )
    if day["articles"].empty:
        st.info("No coverage in this window. Missing scores are not zeros.")
    elif not day["previous_count"]:
        st.caption(f"{summary}  /  No comparable coverage in the previous 24 hours.")
    elif compare_collection:
        hours = (end - prior) / pd.Timedelta(hours=1)
        st.caption(f"{summary}  /  Windows end {hours:.1f} hours apart · {day['previous_count']:,} earlier articles. Not a daily change.")
    else:
        st.caption(f"{summary}  /  Change vs. previous 24 hours ({day['previous_count']:,} articles).")
    if day["previous_count"] and (day["gained_sectors"] or day["lost_sectors"]):
        st.caption(
            f"Coverage changed: {len(day['shared_sectors'])} sectors in common. Each average uses its "
            "own covered sectors. Sector-based changes are hidden when none overlap."
        )

    with st.container(key="readings"):
        for slot, key in zip(st.columns(len(METRIC_COLUMNS)), METRIC_COLUMNS, strict=True):
            value, delta = day["scores"][key], day["deltas"][key]
            slot.metric(
                METRIC_NAMES[key], "—" if value is None else f"{value:.1f}",
                delta=None if delta is None else f"{delta:+.1f} pts", delta_color="off",
            )

    if coverage["attention"] is None:
        st.caption(
            f"Attention needs recent events and {ATTENTION_MIN_HISTORY_DAYS} comparable days "
            f"({coverage['history_days']} available)."
        )
    else:
        st.caption("Attention ranks the latest 24-hour event count against earlier daily snapshots.")
    if day["movers"]:
        st.subheader("Largest sector changes")
        changes = [{"Sector": row["sector"], **{
            METRIC_LABELS[key]: f"{value:+.1f}" for key, value in row["metric_changes"].items()
        }} for row in day["movers"]]
        st.dataframe(changes, hide_index=True, width="stretch")
        st.caption("Sectors with coverage in both windows. Daily sector attention is a relative rank.")
    st.subheader("行业热力图 · 30 天")
    heatmap_mode = st.radio(
        "热力图色阶",
        options=["同行业指标横向比较", "绝对值 0–100"],
        horizontal=True,
        key="market_heatmap_color_mode",
    )
    if not sector_df.empty:
        render_sector_heatmap(
            sector_df,
            color_mode="relative" if heatmap_mode == "同行业指标横向比较" else "absolute",
        )
    if not sector_df.empty:
        st.subheader("30 天 · 行业等权画像")
        market = market_from_sectors(sector_df, attention=None)
        render_radar({key: value for key, value in market.items() if value is not None}, "")
    else:
        st.info("Only unmapped news is available. See market drivers below.")

with drivers_tab:
    driver_title = st.empty()
    driver_window_mode = st.radio(
        "事件窗口",
        options=["Last 48 hours", "Last 30 days"],
        horizontal=True,
        key="market_driver_window",
    )
    requested_driver_window = (
        DRIVER_WINDOW_HOURS if driver_window_mode == "Last 48 hours" else WORKING_SET_DAYS * 24
    )
    drivers = top_driver_articles(
        df,
        limit=5,
        window_hours=requested_driver_window,
        min_events=DRIVER_MIN_EVENTS,
        reference_time=end,
    )
    if driver_window_mode == "Last 48 hours":
        actual_driver_window = int(drivers.attrs.get("driver_window_hours", DRIVER_WINDOW_HOURS))
        driver_window_label = f"last {actual_driver_window} hours"
    else:
        driver_window_label = f"last {WORKING_SET_DAYS} days"
    driver_title.subheader(f"Top Market Drivers ({driver_window_label})")
    render_driver_events(drivers)
