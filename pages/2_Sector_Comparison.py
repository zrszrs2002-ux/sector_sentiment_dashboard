import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.brief_builder import prior_observation
from src.config import METRIC_COLUMNS, METRIC_LABELS
from src.sector_views import WINDOW_LABELS, sector_ranking, sector_window
from src.ui_helpers import (
    METRIC_ACCENT_COLORS,
    apply_radar_theme,
    load_dashboard_history,
    load_selected_articles,
    metric_bar_chart,
    render_sector_heatmap,
)


st.title("Sector Comparison")
df, source_mode = load_selected_articles()
end = pd.Timestamp(df.attrs["as_of"])
window_col, metric_col, support_col = st.columns(3)
days = window_col.selectbox(
    "Window", list(WINDOW_LABELS), index=list(WINDOW_LABELS).index(7),
    format_func=WINDOW_LABELS.get,
)
metric = metric_col.selectbox("Rank by", METRIC_COLUMNS, format_func=METRIC_LABELS.get)
minimum = support_col.selectbox(
    "Minimum events", [1, 3, 5, 10, 25, 50],
    help="Checked independently for each window. Filtering never changes the underlying scores.",
)
prior_end = end - pd.Timedelta(days=days)
if days == 1:
    observed = prior_observation(df, end)
    if observed is not None and observed < prior_end and st.toggle(
        f"Compare with collection on {observed:%Y-%m-%d %H:%M UTC}"
    ):
        prior_end = observed
st.caption(
    f"{source_mode} · {WINDOW_LABELS[days]} ending {end:%Y-%m-%d %H:%M UTC} "
    f"vs. {WINDOW_LABELS[days]} ending {prior_end:%Y-%m-%d %H:%M UTC}."
)
_, current = sector_window(df, end, days, source_mode)
if current.empty:
    st.info("No sector coverage in this window. Try a longer window or see Article Explorer.")
    st.stop()
# A previous 30-day window reaches outside the default working set.
_, previous = sector_window(load_dashboard_history(source_mode), prior_end, days, source_mode)
ranking = sector_ranking(current, previous, metric, minimum)
if ranking.empty:
    st.info(f"No sector has {minimum} events in this window. Lower the minimum or extend the window.")
    st.stop()

st.caption(
    f"{len(ranking)} of {len(current)} covered sectors shown · "
    f"{ranking['change'].notna().sum()} comparable. A dash means no comparable baseline."
)
if metric == "attention":
    st.caption("24h uses within-day ranks. Longer windows use seven-day volume ranks or historical "
               "percentiles. Changes require the same method in both windows.")

target_col, action_col = st.columns([2, 1], vertical_alignment="bottom")
target = target_col.selectbox("Inspect sector", ranking["sector"].tolist(), key="inspect_target")
if action_col.button("View evidence", key="inspect", icon=":material/arrow_forward:", width="stretch"):
    st.session_state["inspect_request"] = (target, days)
    st.switch_page("pages/3_Sector_Detail.py")

rank_tab, heat_tab, radar_tab, table_tab = st.tabs(["Ranking", "Heatmap", "Radar overlay", "All scores"])
with rank_tab:
    title = METRIC_LABELS[metric]
    st.subheader(f"{title} · {WINDOW_LABELS[days]}")
    values = dict(zip(ranking["sector"], ranking[metric], strict=True))
    fig = metric_bar_chart(
        values, color=METRIC_ACCENT_COLORS[metric], height=max(170, len(values) * 34 + 65),
    )
    comparable = ranking["previous"].notna()
    if comparable.any():
        fig.add_trace(go.Scatter(
            x=ranking.loc[comparable, "previous"], y=ranking.loc[comparable, "sector"],
            mode="markers", marker=dict(symbol="diamond", size=10, color="#1B2538",
                                        line=dict(color="white", width=1.5)),
            hovertemplate="%{y}<br>Previous: %{x:.1f}<extra></extra>",
        ))
        st.caption("Bars: current score   /   Diamonds: earlier score")
    st.plotly_chart(fig, width="stretch", theme=None)
    columns = ["sector", metric, "previous", "change", "event_count", "prior_events", "publisher_count"]
    if metric == "attention":
        columns.append("attention_basis")
    scores = ranking[columns].rename(columns={
        "sector": "Sector", metric: title, "previous": "Previous", "change": "Change (pts)",
        "event_count": "Events", "prior_events": "Prior events", "publisher_count": "Publishers",
        "attention_basis": "Basis",
    })
    st.dataframe(scores.round(1), hide_index=True, width="stretch", height="content", placeholder="—",
                 column_config={"Change (pts)": st.column_config.NumberColumn(format="%+.1f")})

with heat_tab:
    mode = st.radio("Color scale", ["Relative", "Absolute 0–100"], horizontal=True)
    render_sector_heatmap(ranking, color_mode="relative" if mode == "Relative" else "absolute")

with radar_tab:
    options = ranking["sector"].tolist()
    selected = st.multiselect("Overlay up to four sectors", options, default=options[:3], max_selections=4)
    if selected:
        radar = go.Figure()
        labels = [METRIC_LABELS[column] for column in METRIC_COLUMNS]
        for sector in selected:
            values = ranking.set_index("sector").loc[sector, METRIC_COLUMNS].astype(float).tolist()
            radar.add_trace(go.Scatterpolar(
                r=values + values[:1], theta=labels + labels[:1], fill="toself",
                name=sector, mode="lines+markers", hovertemplate="%{theta}: %{r:.1f}<extra>%{fullData.name}</extra>",
            ))
        apply_radar_theme(radar, "", height=460)
        radar.update_layout(legend=dict(orientation="h", y=-0.15))
        st.plotly_chart(radar, width="stretch", theme=None)
    else:
        st.info("Select a sector to start comparing scores.")

with table_tab:
    columns = ["sector", "article_count", "event_count", "publisher_count", *METRIC_COLUMNS, "attention_basis"]
    display = ranking[columns].rename(columns={
        "sector": "Sector", "article_count": "Articles", "event_count": "Events",
        "publisher_count": "Publishers", "attention_basis": "Attention basis", **METRIC_LABELS,
    })
    progress = {
        label: st.column_config.ProgressColumn(label, min_value=0, max_value=100, format="%.1f")
        for label in METRIC_LABELS.values()
    }
    st.dataframe(display, width="stretch", hide_index=True, column_config=progress, height="content")
