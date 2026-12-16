import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from src.config import METRIC_COLUMNS, METRIC_LABELS, WORKING_SET_DAYS
from src.daily_snapshots import load_sector_snapshots, sector_trend
from src.driver_analysis import collapse_articles_by_event
from src.sector_views import WINDOW_LABELS, sector_window
from src.ui_helpers import (
    apply_chart_theme,
    apply_radar_theme,
    count_bar_chart,
    load_selected_articles,
    markdown_article_link,
    sentiment_badge_markdown,
)


def split_values(series: pd.Series) -> pd.Series:
    values: list[str] = []
    for item in series.dropna().astype(str):
        values.extend([part.strip() for part in item.split(";") if part.strip()])
    return pd.Series(values)


def metric_table_from_row(row: pd.Series, value_label: str) -> list[dict[str, float | str | None]]:
    return [
        {"Metric": METRIC_LABELS[column], value_label: round(float(row[column]), 1) if pd.notna(row[column]) else None}
        for column in METRIC_COLUMNS
    ]


def render_reports(articles: pd.DataFrame, *, risk: bool = False) -> None:
    if articles.empty:
        st.info("No matching reports in this window.")
        return
    for row in articles.head(10).to_dict("records"):
        with st.container(border=True):
            st.markdown(f"**{markdown_article_link(row['title'], row['url'])}**")
            publisher = row["publisher"] if pd.notna(row["publisher"]) and row["publisher"] else row["source"]
            support = f" · {row['event_article_count']} reports" if "event_article_count" in row else ""
            st.caption(f"{row['published_at']:%Y-%m-%d %H:%M UTC} · {publisher}{support}")
            if risk:
                st.markdown(f"**Risk intensity {row['risk_intensity']:.1f}** · {row['risk_category']}")
            else:
                st.markdown(sentiment_badge_markdown(row["sentiment_score"]), unsafe_allow_html=True)
            evidence = row["risk_evidence" if risk else "evidence_sentence"]
            if pd.notna(evidence) and str(evidence).strip():
                st.caption(f"Evidence · {evidence}")


st.title("Sector Detail")
df, source_mode = load_selected_articles()
end = pd.Timestamp(df.attrs["as_of"])
request = st.session_state.pop("inspect_request", None)
if request:
    st.session_state["detail_sector"], st.session_state["detail_days"] = request

st.session_state.setdefault("detail_days", WORKING_SET_DAYS)
window, choice, action = st.columns([1, 1.5, 1.2], vertical_alignment="bottom")
days = window.selectbox(
    "Window", list(WINDOW_LABELS), format_func=WINDOW_LABELS.get, key="detail_days",
)
articles, scores = sector_window(df, end, days, source_mode)
if scores.empty:
    st.info("No sector coverage in this window. Try a longer window or see Article Explorer.")
    st.stop()
options = scores["sector"].tolist()
if st.session_state.get("detail_sector") not in options:
    st.session_state.pop("detail_sector", None)
selected_sector = choice.selectbox("Select sector", options, key="detail_sector")
sector_articles = articles[articles["sector"].eq(selected_sector)]
sector_row = scores.set_index("sector").loc[selected_sector]
if action.button("Open articles", key="open_reports", icon=":material/article:", width="stretch"):
    st.session_state["report_focus"] = {
        "sector": selected_sector, "days": days, "end": end.isoformat(),
        "source": source_mode, "replay": st.session_state.get("replay_as_of"),
    }
    st.switch_page("pages/4_Article_Explorer.py")

st.caption(
    f"{source_mode} · {int(sector_row['article_count']):,} articles · {int(sector_row['event_count']):,} events "
    f"· {int(sector_row['publisher_count']):,} publishers · Attention: {sector_row['attention_basis']}"
)
with st.container(key="readings"):
    for slot, key in zip(st.columns(len(METRIC_COLUMNS)), METRIC_COLUMNS, strict=True):
        slot.metric(METRIC_LABELS[key], f"{sector_row[key]:.1f}")

evidence_tab, profile_tab, trend_tab, table_tab = st.tabs(["Evidence", "Profile", "Trend", "All evidence"])
with evidence_tab:
    view = st.radio("Show", ["Risk signals", "Positive", "Negative"], horizontal=True)
    grouped = st.toggle("One representative per event", value=True)
    reports = collapse_articles_by_event(sector_articles) if grouped else sector_articles
    if grouped:
        st.caption("Highest-weight report per event, as used for sector risk. Turn off to inspect other coverage.")
    if view == "Risk signals":
        matching = reports[reports["risk_intensity"].gt(0)].sort_values("risk_intensity", ascending=False)
    elif view == "Positive":
        matching = reports[reports["sentiment_score"].gt(0.05)].sort_values("sentiment_score", ascending=False)
    else:
        matching = reports[reports["sentiment_score"].lt(-0.05)].sort_values("sentiment_score")
    st.caption(f"Showing {min(10, len(matching))} of {len(matching)} matches. Open articles for all reports.")
    render_reports(matching, risk=view == "Risk signals")

with profile_tab:
    labels = [METRIC_LABELS[column] for column in METRIC_COLUMNS]
    values = [float(sector_row[column]) for column in METRIC_COLUMNS]
    values_closed = values + values[:1]
    labels_closed = labels + labels[:1]
    fig = go.Figure(
        data=[
            go.Scatterpolar(
                r=values_closed,
                theta=labels_closed,
                fill="toself",
                name=selected_sector,
                mode="lines+markers",
                hovertemplate="%{theta}: %{r:.1f}<extra></extra>",
                marker=dict(size=6),
            )
        ]
    )
    apply_radar_theme(fig, "", height=330)
    st.plotly_chart(fig, width="stretch", theme=None)
    category = st.radio("Count mentions", ["Companies", "Topics", "Risk categories"], horizontal=True)
    field = {"Companies": "companies", "Topics": "topic", "Risk categories": "risk_category"}[category]
    counts = split_values(sector_articles[field]).value_counts()
    if counts.empty:
        st.info("No mentions in this category.")
    else:
        st.plotly_chart(count_bar_chart(counts, color="#4098e6"), width="stretch", theme=None)

with trend_tab:
    st.caption("Saved daily snapshots use their original lookback, not the window selected above.")
    trend_days = st.radio("Trend window", [7, 30], index=1, horizontal=True)
    snapshot_trend = sector_trend(
        load_sector_snapshots(source_mode), selected_sector, end, trend_days
    )
    snapshot_day_count = len(snapshot_trend)
    if snapshot_day_count:
        revisions = " / ".join(snapshot_trend["pipeline_revision"].unique())
        st.caption(
            f"{snapshot_day_count} of {trend_days} UTC days covered · Latest: {snapshot_trend.snapshot_date.max()} "
            f"· Pipeline: {revisions}. Lines stop at missing days and revision changes."
        )
    if snapshot_day_count < 2:
        st.info(f"{snapshot_day_count} day(s) of snapshots in this window; the trend chart needs at least 2 days of data")
        if snapshot_day_count:
            latest_snapshot = snapshot_trend.sort_values("snapshot_date").iloc[-1]
            st.dataframe(
                metric_table_from_row(latest_snapshot, "Latest snapshot value"),
                width="stretch",
                hide_index=True,
            )
        else:
            st.dataframe(
                metric_table_from_row(sector_row, "Selected window"),
                width="stretch",
                hide_index=True,
            )
    else:
        plot_df = snapshot_trend.copy()
        plot_df["snapshot_date_label"] = pd.to_datetime(plot_df["snapshot_date"])
        plot_df = plot_df.rename(columns=METRIC_LABELS)
        metric_display_columns = [METRIC_LABELS[column] for column in METRIC_COLUMNS]
        trend_fig = px.line(
            plot_df,
            x="snapshot_date_label",
            y=metric_display_columns,
            markers=True,
            line_group="segment",
            hover_data=["pipeline_revision"],

        )
        trend_fig.update_traces(mode="lines+markers")
        trend_fig.update_xaxes(type="date")
        trend_fig.update_layout(legend=dict(orientation="h"), xaxis_title=None, yaxis_title="Score (0–100)",
                                margin=dict(t=12, l=10, r=12, b=6))
        apply_chart_theme(trend_fig)
        st.plotly_chart(trend_fig, width="stretch", theme=None)

with table_tab:
    st.dataframe(
        sector_articles[["title", "published_at", "event_id", "risk_intensity", "risk_evidence", "evidence_sentence"]],
        width="stretch", hide_index=True, placeholder="—",
    )
