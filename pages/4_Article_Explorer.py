import pandas as pd
import streamlit as st

from src.data_loader import REAL_DATA_LABEL, analysis_window
from src.driver_analysis import collapse_articles_by_event
from src.rss_sources import split_multi_value
from src.sector_views import WINDOW_LABELS
from src.ui_helpers import (
    article_url,
    load_dashboard_history,
    load_selected_articles,
    markdown_article_link,
    sentiment_badge_markdown,
    url_column_config,
)


PAGE_SIZE = 12
NO_RISK_LABEL = "No risk"


def first_page() -> None:
    st.session_state["explorer_page"] = 1


def clear_focus() -> None:
    st.session_state.pop("report_focus", None)
    first_page()


def facet(label: str, values: pd.Series) -> pd.Series:
    """OR within a facet, AND across facets. Unselected facets do not hide missing values."""
    parts = values.fillna("").map(split_multi_value)
    options = sorted({item for row in parts for item in row}, key=str.casefold)
    chosen = st.multiselect(label, options, placeholder="All", on_change=first_page)
    if not chosen:
        return pd.Series(True, index=values.index)
    return parts.map(set(chosen).isdisjoint).eq(False)


st.title("Article Explorer")
focus = st.session_state.get("report_focus")
if focus and (focus["source"] != st.session_state.get("data_source_mode", REAL_DATA_LABEL)
              or focus["replay"] != st.session_state.get("replay_as_of")):
    clear_focus()
    focus = None
history_col, group_col = st.columns(2)
if focus:
    source_mode = focus["source"]
    end = pd.Timestamp(focus["end"])
    days = focus["days"]
    df = analysis_window(load_dashboard_history(source_mode), end, pd.Timedelta(days=days))
    df = df[df["sector"].eq(focus["sector"])]
    history_col.button("Clear sector focus", key="clear_focus", on_click=clear_focus)
    st.info(f"{focus['sector']} · {WINDOW_LABELS[days]} ending {end:%Y-%m-%d %H:%M UTC}")
else:
    load_all_history = history_col.checkbox(
        "Load full history", help="Include archived records outside the 30-day window.", on_change=first_page
    )
    df, source_mode = load_selected_articles(load_all_history=load_all_history)
group_by_event = group_col.checkbox(
    "Group by event", help="Choose the highest-weight article among matching reports.", on_change=first_page
)
st.caption(f"{source_mode} · Publication times in UTC · Leave filters empty to include all.")
search_col, date_col = st.columns([3, 2])
query = search_col.text_input(
    "Search", placeholder="Headline, ticker, company, topic or event ID", on_change=first_page
).strip()
valid_times = df["published_at"].dropna()
if not valid_times.empty:
    first, last = valid_times.min().date(), valid_times.max().date()
    dates = date_col.date_input(
        "Publish date range", value=(first, last), min_value=first, max_value=last, on_change=first_page
    )
    if dates:
        # During range entry Streamlit returns a one-element tuple; clearing returns ().
        start = pd.Timestamp(dates[0], tz="UTC")
        stop = pd.Timestamp(dates[-1], tz="UTC") + pd.Timedelta(days=1)
        df = df[df["published_at"].between(start, stop, inclusive="left")]
        if len(dates) == 1:
            date_col.caption("Showing one day. Select an end date to extend the range.")

df = df.copy()
df["risk_category"] = df["risk_category"].fillna("").str.strip().replace("", NO_RISK_LABEL)
df.loc[df["processing_error"].fillna("").ne(""), "risk_category"] = "Processing failed"
df["sector"] = df["sector"].fillna("").replace("", "Unmapped")
df["publisher"] = df["publisher"].fillna("").replace("", pd.NA).fillna(df["source"])

matches = pd.Series(True, index=df.index)
for col, (label, field) in zip(st.columns(4), [
    ("Sector", "sector"), ("Risk category", "risk_category"),
    ("Publisher", "publisher"), ("News source", "source"),
], strict=True):
    with col:
        matches &= facet(label, df[field])
if query:
    fields = ["title", "tickers", "companies", "topic", "event_id"]
    matches &= df[fields].apply(
        lambda column: column.astype("string").str.contains(query, case=False, regex=False, na=False)
    ).any(axis=1)

sorts = {
    "Newest first": ("published_at", False),
    "Highest risk": ("risk_intensity", False),
    "Most positive": ("sentiment_score", False),
    "Most negative": ("sentiment_score", True),
}
sort_col, view_col = st.columns(2)
sort_mode = sort_col.selectbox("Sort by", list(sorts), on_change=first_page)
view_mode = view_col.radio(
    "Result view", ["Card view (clickable titles)", "Full table"], horizontal=True,
    key="article_explorer_view_mode",
)
filtered_articles = df.loc[matches]
filtered = collapse_articles_by_event(filtered_articles) if group_by_event else filtered_articles
field, ascending = sorts[sort_mode]
filtered = filtered.sort_values(field, ascending=ascending, kind="stable")
metric_label = "Events after filtering" if group_by_event else "Articles after filtering"
st.metric(metric_label, len(filtered))
if filtered.empty:
    st.info("No matching articles. Clear a filter or extend the date range.")
    st.stop()
if group_by_event:
    st.caption(f"{len(filtered_articles):,} matching articles · Grouping applies after filtering.")

detail_columns = [
    "event_id",
    "source",
    "publisher",
    "source_count",
    "published_at",
    "topic",
    "tickers",
    "mapping_method",
    "mapping_evidence",
    "sentiment_engine",
    "sentiment_score",
    "optimism",
    "fear",
    "uncertainty",
    "agg_weight",
    "source_weight",
    "content_level",
    "rescored",
    "risk_intensity",
    "risk_evidence",
    "evidence_sentence",
]
if group_by_event:
    detail_columns.insert(1, "event_article_count")
detail_number_format = {
    "sentiment_score": "{:.3f}",
    "optimism": "{:.1f}",
    "fear": "{:.1f}",
    "uncertainty": "{:.1f}",
    "risk_intensity": "{:.1f}",
    "agg_weight": "{:.4f}",
    "source_weight": "{:.2f}",
}

if view_mode == "Card view (clickable titles)":
    page_count = (len(filtered) + PAGE_SIZE - 1) // PAGE_SIZE
    page = 1
    if page_count > 1:
        if st.session_state.get("explorer_page", 1) > page_count:
            first_page()
        page = st.number_input("Page", 1, page_count, key="explorer_page", width=140)
    start = (page - 1) * PAGE_SIZE
    cards = filtered.iloc[start:start + PAGE_SIZE]
    st.caption(f"Showing {start + 1:,}–{start + len(cards):,} of {len(filtered):,} · Page {page} of {page_count}")
    for row in cards.to_dict("records"):
        with st.container(border=True):
            st.markdown(f"**{markdown_article_link(row['title'], row['url'])}**")
            stamp = row["published_at"]
            when = stamp.strftime("%Y-%m-%d %H:%M UTC") if pd.notna(stamp) else "Time unknown"
            st.caption(f"{when} · {row['publisher']} · {row['sector']} · {row['risk_category']}")
            st.markdown(sentiment_badge_markdown(row["sentiment_score"]), unsafe_allow_html=True)
            if group_by_event and row["event_article_count"] > 1:
                with st.expander(f"All {row['event_article_count']} matching reports"):
                    for member in row["event_articles"]:
                        st.markdown(f"- {markdown_article_link(member['title'], member['url'])} · {member['publisher']}")
            with st.expander("Article details"):
                details = {}
                for column in detail_columns:
                    value = row.get(column)
                    if pd.isna(value) or value == "":
                        continue
                    if column in detail_number_format:
                        value = detail_number_format[column].format(float(value))
                    details[column] = str(value)
                st.table(pd.Series(details, name="Value").to_frame())
else:
    display_columns = ["title", "sector", "risk_category", *detail_columns, "url"]
    number_column_config = {
        "sentiment_score": st.column_config.NumberColumn(format="%.3f"),
        "optimism": st.column_config.NumberColumn(format="%.1f"),
        "fear": st.column_config.NumberColumn(format="%.1f"),
        "uncertainty": st.column_config.NumberColumn(format="%.1f"),
        "risk_intensity": st.column_config.NumberColumn(format="%.1f"),
        "agg_weight": st.column_config.NumberColumn(format="%.4f"),
        "source_weight": st.column_config.NumberColumn(format="%.2f"),
    }
    st.dataframe(
        filtered[display_columns].assign(url=filtered["url"].map(article_url)),
        width="stretch",
        hide_index=True,
        column_config={**url_column_config(), **number_column_config},
    )
