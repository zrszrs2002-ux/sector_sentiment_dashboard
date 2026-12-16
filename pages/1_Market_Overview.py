import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.aggregation import market_from_sectors, sector_metrics
from src.brief_builder import day_comparison
from src.brief_generator import read_latest_brief
from src.config import (
    ATTENTION_MIN_HISTORY_DAYS,
    DISCLAIMER,
    PIPELINE_REVISION,
    DRIVER_MIN_EVENTS,
    DRIVER_WINDOW_HOURS,
    METRIC_COLUMNS,
    METRIC_LABELS,
    WORKING_SET_DAYS,
)
from src.driver_analysis import top_driver_articles
from src.rss_sources import distinct_value_count
from src.ui_helpers import (
    apply_radar_theme,
    load_selected_articles,
    markdown_article_link,
    render_sector_heatmap,
)


def render_radar(scores: dict[str, float], title: str) -> None:
    labels = [METRIC_LABELS[column] for column in scores]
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
                mode="lines+markers+text",
                text=[f"{v:.0f}" for v in values_closed],
                textposition="top center",
                marker=dict(size=6),
            )
        ]
    )
    style = apply_radar_theme(fig, title, height=430)
    fig.update_traces(textfont=dict(size=11, color=style["point_label"]))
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
            boost_label = " \u00b7 coverage boost applied" if bool(row.get("coverage_boost_applied")) else ""
            macro_label = " \u00b7 macro guaranteed" if bool(row.get("macro_guaranteed")) else ""
            st.caption(
                f"{row.get('sector', 'Unmapped')} \u00b7 {row.get('topic', '')} \u00b7 "
                f"Event impact {float(row.get('driver_score', 0) or 0):.1f} · "
                f"Representative sentiment {float(row.get('sentiment_score', 0) or 0):+.2f} \u00b7 {source_count} outlets"
                f"{boost_label}{macro_label}"
            )
            st.write(str(row.get("driver_reason", "")))

            evidence = row.get("evidence_sentence")
            if pd.notna(evidence) and str(evidence).strip():
                st.caption(f"Evidence · {evidence}")
            risk = row.get("risk_evidence")
            if pd.notna(risk) and str(risk).strip() and risk != evidence:
                st.caption(f"Risk evidence · {risk}")

            if article_count > 1:
                other_media_count = max(0, source_count - 1)
                media_label = (
                    f"{other_media_count} other outlets covered this"
                    if other_media_count
                    else f"{article_count - 1} other reprint(s) of this story"
                )
                with st.expander(f"{media_label} \u00b7 view all {article_count} articles in this cluster"):
                    for article in row.get("event_articles", []):
                        st.markdown(
                            f"- {markdown_article_link(article.get('title'), article.get('url'))}  "
                            f"  {article.get('publisher', '') or article.get('source', '')} \u00b7 "
                            f"{fmt_time(article.get('published_at'))}"
                        )
        st.write("")


df, source_mode = load_selected_articles()
end = pd.Timestamp(df.attrs["as_of"])
sector_df = sector_metrics(df, data_source=source_mode)
sector_df = sector_df[sector_df["article_count"].gt(0)]
day = day_comparison(df, source_mode, end)
coverage = day["coverage"]
market = market_from_sectors(sector_df, coverage["attention"])
scores = {key: value for key, value in market.items() if value is not None}

st.title("Market Overview")
st.caption(
    f"{source_mode} · {WORKING_SET_DAYS}-day window ending {fmt_time(end)} · "
    f"Last collection in window: {fmt_time(df['collected_at'].max())}"
)
st.caption(DISCLAIMER)
articles, events, publishers, sectors = st.columns(4)
articles.metric("Articles", f"{len(df):,}")
events.metric("Distinct events", f"{df['event_id'].fillna(df['article_id']).nunique():,}")
publishers.metric("Publishers", f"{distinct_value_count(df['publisher'], df['source']):,}")
sectors.metric("Covered sectors", f"{len(sector_df)} / 11")

left, right = st.columns([1, 1.1], gap="large")
with left:
    if not sector_df.empty:
        render_radar(scores, "Market signals · 30 days")
        st.caption("Equal weight per covered sector. Missing coverage is not a zero score.")
    else:
        st.info("Only unmapped news is available. See market drivers below.")
    if coverage["attention"] is None:
        st.caption(
            f"Market attention: insufficient history or no recent events "
            f"({coverage['history_days']}/{ATTENTION_MIN_HISTORY_DAYS} comparable days required)."
        )
    else:
        st.caption("Market attention ranks the latest 24-hour event count against earlier daily snapshots.")

with right:
    st.subheader("Last 24 hours")
    st.caption(
        f"{len(day['articles']):,} articles · {coverage['event_count_24h']:,} events · "
        f"{coverage['publisher_count_24h']:,} publishers"
    )
    if not day["previous_count"]:
        st.info("No comparable previous 24-hour window. Changes are unavailable, not zero.")
    else:
        st.caption(f"Change in points vs. previous 24 hours ({day['previous_count']:,} articles).")
    for group in (METRIC_COLUMNS[:3], METRIC_COLUMNS[3:]):
        for slot, key in zip(st.columns(3), group, strict=True):
            value, delta = day["scores"][key], day["deltas"][key]
            slot.metric(
                METRIC_LABELS[key], "—" if value is None else f"{value:.1f}",
                delta=None if delta is None else f"{delta:+.1f} pts", delta_color="off",
            )
    if day["movers"]:
        st.markdown("**Largest sector changes**")
        changes = [{"Sector": row["sector"], **{
            METRIC_LABELS[key]: f"{value:+.1f}" for key, value in row["metric_changes"].items()
        }} for row in day["movers"]]
        st.dataframe(changes, hide_index=True, width="stretch")
        st.caption("Sectors with coverage in both windows. Daily sector attention is a relative rank.")

brief = read_latest_brief(source_mode)
meta = brief["metadata"]
if brief["content"]:
    cutoff = pd.to_datetime(meta.get("data_window_end"), utc=True, errors="coerce")
    current = (
        meta.get("pipeline_revision") == PIPELINE_REVISION and pd.notna(cutoff)
        and pd.Timedelta(0) <= end - cutoff < pd.Timedelta(days=1)
    )
    heading = "Daily Market Brief" if current else "Archived Market Brief"
    with st.expander(f"{heading} · {fmt_time(cutoff)}", expanded=False):
        st.caption(
            f"{source_mode} · {meta.get('summary_source', 'Rule template')} {meta.get('model_id', '')} · "
            f"Generated: {meta.get('generated_at_local', meta.get('generated_at', 'unknown'))}"
        )
        if not current:
            st.warning("A different window or scoring revision was used. This is not a current comparison.")
        st.markdown(brief["content"])
else:
    st.caption("No saved brief for this source. The analysis above uses articles only.")

st.subheader("Sector Heatmap")
heatmap_mode = st.radio(
    "Heatmap color mode",
    options=["Cross-sectional (relative)", "Absolute 0-100 scale"],
    horizontal=True,
    key="market_heatmap_color_mode",
)
if not sector_df.empty:
    render_sector_heatmap(
        sector_df,
        color_mode="relative" if heatmap_mode == "Cross-sectional (relative)" else "absolute",
    )

driver_title = st.empty()
driver_window_mode = st.radio(
    "Driver event window",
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
