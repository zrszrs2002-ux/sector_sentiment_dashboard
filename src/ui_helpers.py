from html import escape
from urllib.parse import quote, urlsplit

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.colors import sample_colorscale, unlabel_rgb

from src.config import (
    DATA_DIR, DEMO_PROCESSED_ARTICLES_PATH, METRIC_COLUMNS, METRIC_LABELS,
    REAL_PROCESSED_ARTICLES_PATH, WORKING_SET_DAYS,
)
from src.model_replay import REPLAY_PATH, verified_view
from src.data_loader import (
    DEMO_DATA_LABEL, REAL_DATA_LABEL, analysis_window, collection_cutoffs,
    filter_working_set, load_articles, load_real_articles, replay_time,
)

# Heatmap colors follow metric semantics: green = optimism, red tones = caution metrics, blue = attention.
_HEATMAP_COLOR_SCALES = {
    "relative": {
        "optimism": "Greens",
        "fear": "RdYlGn_r",
        "uncertainty": "RdYlGn_r",
        "attention": "Blues",
        "disagreement": "RdYlGn_r",
        "risk_intensity": "RdYlGn_r",
    },
    "absolute": {
        "optimism": "Greens",
        "fear": "Reds",
        "uncertainty": "RdYlGn_r",
        "attention": "Blues",
        "disagreement": "RdYlGn_r",
        "risk_intensity": "RdYlGn_r",
    },
}

# Semantic primary colors for the six metrics in bar charts, rankings, and similar views, aligned with heatmap logic:
# green = optimism, red = caution metrics (fear/uncertainty/disagreement/risk), blue = attention.
METRIC_ACCENT_COLORS = {
    "optimism": "#3fb950",
    "fear": "#e5534b",
    "uncertainty": "#e0883f",
    "attention": "#4098e6",
    "disagreement": "#c76ae0",
    "risk_intensity": "#f2495c",
}


def get_theme_mode() -> str:
    """Return the active chart color mode, either ``light`` or ``dark``.

    Read Streamlit's native System/Light/Dark theme selection from the top-right
    menu. If detection fails, such as immediately after a theme switch, default
    to dark mode.
    """
    try:
        theme_type = st.context.theme.type
    except Exception:
        theme_type = None
    return theme_type if theme_type in ("light", "dark") else "dark"


def shorten_label(text: object, max_len: int = 16) -> str:
    """Truncate long axis labels with an ellipsis while retaining full text in hover content."""
    label = str(text or "")
    return label if len(label) <= max_len else label[: max_len - 1].rstrip() + "…"


def radar_style(theme_mode: str | None = None) -> dict:
    """Return radar colors adapted to light/dark themes for readable backgrounds and text."""
    mode = theme_mode or get_theme_mode()
    if mode == "light":
        return {
            "bg": "rgba(90,100,120,0.07)",
            "grid": "rgba(70,74,84,0.35)",
            "line": "rgba(70,74,84,0.55)",
            "radial_tick": "rgba(35,38,46,0.95)",
            "angular_tick": "rgba(20,22,28,0.98)",
            "title": "#14161c",
            "point_label": "rgba(20,95,210,0.95)",
            "legend_text": "rgba(20,22,28,0.92)",
        }
    return {
        "bg": "rgba(120,120,130,0.18)",
        "grid": "rgba(180,180,180,0.55)",
        "line": "rgba(180,180,180,0.65)",
        "radial_tick": "#FFFFFF",
        "angular_tick": "#FFFFFF",
        "title": "#FFFFFF",
        "point_label": "#FFFFFF",
        "legend_text": "#FFFFFF",
    }


def apply_radar_theme(
    fig: go.Figure,
    title: str,
    theme_mode: str | None = None,
    radial_tick_size: int = 11,
    angular_tick_size: int = 12,
    height: int = 430,
) -> dict:
    """Apply shared radar colors and typography, returning the style dictionary for point-label colors."""
    style = radar_style(theme_mode)
    fig.update_layout(
        title=dict(text=title, x=0.5, xanchor="center", font=dict(color=style["title"], size=16)),
        paper_bgcolor="rgba(0,0,0,0)",
        font=dict(color=style["angular_tick"]),
        polar=dict(
            bgcolor=style["bg"],
            radialaxis=dict(
                visible=True,
                range=[0, 100],
                dtick=25,
                gridcolor=style["grid"],
                gridwidth=1.5,
                linecolor=style["line"],
                linewidth=1.5,
                tickfont=dict(size=radial_tick_size, color=style["radial_tick"]),
            ),
            angularaxis=dict(
                rotation=90,
                direction="clockwise",
                tickfont=dict(size=angular_tick_size, color=style["angular_tick"]),
                gridcolor=style["grid"],
                gridwidth=1.5,
                linecolor=style["line"],
                linewidth=1.5,
            ),
        ),
        legend=dict(font=dict(color=style["legend_text"])),
        height=height,
        margin=dict(t=66 if title else 42, b=42, l=90, r=90),
    )
    return style


def apply_chart_theme(fig: go.Figure, theme_mode: str | None = None) -> None:
    """Apply theme-adaptive transparent backgrounds and text/grid colors to standard bar and line charts."""
    mode = theme_mode or get_theme_mode()
    text_color = "rgba(230,230,230,0.95)" if mode == "dark" else "rgba(25,28,34,0.92)"
    grid_color = "rgba(255,255,255,0.12)" if mode == "dark" else "rgba(0,0,0,0.08)"
    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=text_color),
        xaxis=dict(gridcolor=grid_color, zerolinecolor=grid_color),
        yaxis=dict(gridcolor=grid_color, zerolinecolor=grid_color),
        legend=dict(font=dict(color=text_color)),
    )


def article_url(url: object) -> str:
    """Accept HTTP(S) article links only and encode Markdown delimiter characters."""
    if not isinstance(url, str):
        return ""
    href = url.strip()
    if any(ord(char) < 32 or char == "\\" for char in href):
        return ""
    try:
        parsed = urlsplit(href)
        if (parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None
                or any(c.isspace() for c in parsed.netloc)):
            return ""
        # Accessing the port also validates it.
        if parsed.port == 0:
            return ""
    except ValueError:
        return ""
    return quote(href, safe=":/?#[]@!$&'*+,;=%~")


def markdown_article_link(title: object, url: object) -> str:
    """Keep feed headlines inside a single label, including when the URL is missing."""
    label = " ".join(title.split()) if isinstance(title, str) else ""
    label = escape(label or "Untitled", quote=False)
    for char in "\\[]()*_!|~`":
        label = label.replace(char, "\\" + char)
    href = article_url(url)
    return f"[{label}]({href})" if href else label


def sentiment_badge_markdown(score: object, precision: int = 3) -> str:
    """Return a sentiment badge: green for positive, red for negative, and gray near zero."""
    try:
        value = float(score)
    except (TypeError, ValueError):
        return "`Sentiment N/A`"
    if value > 0.05:
        color = "#3fb950"
    elif value < -0.05:
        color = "#e5534b"
    else:
        color = "#8a8f98"
    return f"<span style='color:{color}; font-weight:600;'>● Sentiment {value:+.{precision}f}</span>"


def metric_bar_chart(
    values_by_label: dict[str, float],
    color: str | list[str] = "#4098e6",
    height: int = 260,
    value_range: tuple[float, float] = (0, 100),
) -> go.Figure:
    """Build a reusable horizontal bar chart for compact row/column summaries.

    ``color`` may be one color for all bars or a list matching
    ``values_by_label`` for per-bar colors.
    """
    full_labels = list(values_by_label.keys())
    labels = full_labels
    values = [float(v) for v in values_by_label.values()]
    bar_colors = color if isinstance(color, list) else [color] * len(labels)
    fig = go.Figure(
        go.Bar(
            x=values,
            y=labels,
            orientation="h",
            marker=dict(color=bar_colors, line=dict(width=0)),
            text=[f"{v:.1f}" for v in values],
            textposition="outside",
            cliponaxis=False,
            customdata=full_labels,
            hovertemplate="%{customdata}: %{x:.1f}<extra></extra>",
        )
    )
    fig.update_layout(
        height=height,
        margin=dict(t=10, b=36, l=10, r=30),
        xaxis=dict(range=[value_range[0], value_range[1] * 1.12], title=None, automargin=True),
        yaxis=dict(autorange="reversed", title=None, automargin=True),
        showlegend=False,
    )
    apply_chart_theme(fig)
    return fig


def sector_balance_chart(sectors: pd.DataFrame) -> go.Figure:
    """Show an explicitly signed spread and its support, with a shared zero axis."""
    covered = sectors[sectors["article_count"].gt(0)].copy()
    covered["spread"] = covered["optimism"] - covered["fear"]
    covered = covered.sort_values("spread", ascending=False, kind="stable")
    spread = covered["spread"]
    span = max(10, spread.abs().max() * 1.55)
    fig = go.Figure(go.Bar(
        x=spread, y=covered["sector"], orientation="h",
        marker_color=["#239F91" if x >= 0 else "#E57455" for x in spread],
        text=[f"{x:+.1f}" for x in spread], textposition="outside", cliponaxis=False,
        customdata=covered[["optimism", "fear", "article_count", "event_count"]].to_numpy(),
        hovertemplate=(
            "<b>%{y}</b><br>Optimism %{customdata[0]:.1f} − Fear %{customdata[1]:.1f}"
            "<br>Balance %{x:+.1f} pts<br>%{customdata[2]:,.0f} articles · "
            "%{customdata[3]:,.0f} events<extra></extra>"
        ),
    ))
    apply_chart_theme(fig)
    fig.update_xaxes(range=[-span, span], showticklabels=False, showgrid=False, zeroline=True,
                     zerolinecolor="rgba(128,145,160,0.65)")
    fig.update_yaxes(autorange="reversed", automargin=True, showgrid=False, tickfont_size=11)
    fig.update_layout(height=330, margin=dict(t=12, b=12, l=4, r=12), bargap=0.4)
    return fig


def count_bar_chart(counts: pd.Series, color: str, height: int = 300, top_n: int = 8) -> go.Figure:
    """Plot the top ``top_n`` value counts horizontally, largest first, without truncating axis text."""
    top_counts = counts.head(top_n).iloc[::-1]
    full_labels = top_counts.index.astype(str).tolist()
    fig = go.Figure(
        go.Bar(
            x=top_counts.values,
            y=full_labels,
            orientation="h",
            marker=dict(color=color, line=dict(width=0)),
            text=top_counts.values,
            textposition="outside",
            cliponaxis=False,
            customdata=full_labels,
            hovertemplate="%{customdata}: %{x}<extra></extra>",
        )
    )
    fig.update_layout(
        height=height,
        margin=dict(t=10, b=36, l=10, r=30),
        xaxis=dict(title=None, automargin=True),
        yaxis=dict(title=None, automargin=True, tickmode="array", tickvals=full_labels,
                   ticktext=[shorten_label(label, 18) for label in full_labels]),
        showlegend=False,
    )
    apply_chart_theme(fig)
    return fig


@st.cache_data(show_spinner=False, max_entries=4)
def _cached_articles(source_mode: str, file_versions: tuple, use_model: bool, evaluation: bool) -> pd.DataFrame:
    # Cache the immutable input only. Time windows and weights move on every rerun.
    # The fixed annotation cohort must remain aligned to the original archive.
    frame = (load_real_articles(load_all_history=True) if evaluation and source_mode == REAL_DATA_LABEL
             else load_articles(source_mode=source_mode, load_all_history=True))
    return verified_view(frame) if use_model else frame


def load_dashboard_history(source_mode: str, *, evaluation=False) -> pd.DataFrame:
    paths = ([REAL_PROCESSED_ARTICLES_PATH] if source_mode == REAL_DATA_LABEL
             else [DEMO_PROCESSED_ARTICLES_PATH, DATA_DIR / "demo_articles.csv"])
    use_model = (source_mode == REAL_DATA_LABEL and REPLAY_PATH.is_file() and
                 st.session_state.get("score_view", "FinBERT") == "FinBERT")
    if use_model:
        paths.append(REPLAY_PATH)
    versions = []
    for path in paths:
        try:
            stat = path.stat()
            versions.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            versions.append((str(path), None, None))
    return _cached_articles(source_mode, tuple(versions), use_model, evaluation)


def render_cutoff_selector(source_mode: str) -> None:
    """Mount in the app shell so the selection survives page changes."""
    st.session_state["replay_as_of"] = None
    if source_mode != REAL_DATA_LABEL:
        return
    times = collection_cutoffs(load_dashboard_history(source_mode), pd.Timestamp.now(tz="UTC"))
    if not times:
        return
    choice = st.sidebar.selectbox(
        "Analysis cutoff", ["Automatic", *(t.isoformat() for t in times)],
        format_func=lambda value: value if value == "Automatic" else f"{pd.Timestamp(value):%Y-%m-%d %H:%M UTC}",
        help="Replay the last collection of a UTC day with current rules and saved event IDs. "
             "The collector, brief generator and annotation evaluation always run independently.",
    )
    if choice != "Automatic":
        st.session_state["replay_as_of"] = choice


def load_selected_articles(load_all_history: bool = False):
    """An archived view is explicit; never move the publication clock to fit old news."""
    source_mode = st.session_state.get("data_source_mode", REAL_DATA_LABEL)
    history = load_dashboard_history(source_mode)
    if history.empty and source_mode == REAL_DATA_LABEL:
        st.warning("Real news is missing or unreadable. Showing the offline demo instead.")
        source_mode = DEMO_DATA_LABEL
        history = load_dashboard_history(source_mode)
    demo = source_mode == DEMO_DATA_LABEL
    chosen = None if demo else st.session_state.get("replay_as_of")
    now = pd.Timestamp.now(tz="UTC")
    if chosen:
        end = min(pd.Timestamp(chosen), now)
        st.info(f"Historical replay · {end:%Y-%m-%d %H:%M UTC} · Current rules, retained event IDs.")
        if load_all_history:
            return history[history["collected_at"].le(end) & history["published_at"].le(end)].copy(), source_mode
        df = analysis_window(history, end, pd.Timedelta(days=WORKING_SET_DAYS))
    elif load_all_history and not history.empty:
        return history, source_mode
    else:
        df = filter_working_set(history, replay=demo)
    if not demo and not chosen and df.empty and not history.empty:
        times = collection_cutoffs(history, now)
        if times:
            df = analysis_window(history, times[0], pd.Timedelta(days=WORKING_SET_DAYS))
            st.warning(
                f"Historical replay · {times[0]:%Y-%m-%d %H:%M UTC} · No live coverage. Fetch news to refresh."
            )
    elif demo and not df.empty:
        st.info(f"Demo replay · simulated articles as of {replay_time(df):%Y-%m-%d %H:%M UTC}.")
    elif not df.empty and df["published_at"].max() < pd.Timestamp(df.attrs["as_of"]) - pd.Timedelta(hours=24):
        st.warning("No articles published in the last 24 hours. The longer window still has coverage.")
    if df.empty:
        st.info("No usable articles. Fetch news in the sidebar, or select a populated data source.")
        st.stop()
    return df, source_mode


def url_column_config(label: str = "Link") -> dict:
    return {"url": st.column_config.LinkColumn(label, display_text="Open")}


# Sequential-scale endpoints approach pure white/black. Relative min-max mapping can pin the lowest sector
# to near-white and create a harsh visual break, so compress the scale to keep the light end visible.
# Diverging scales such as RdYlGn_r already have saturated endpoints and need no compression.
_SEQUENTIAL_SCALES = frozenset({"Greens", "Blues", "Reds"})
_SEQUENTIAL_BAND = (20.0, 85.0)


def heatmap_color_values(
    values: pd.Series, color_mode: str = "relative", sequential: bool = False
) -> pd.Series:
    """Return 0-100 color positions while preserving raw values for labels."""
    raw = pd.to_numeric(values, errors="coerce").fillna(0.0).astype(float)
    if color_mode == "absolute":
        return raw.clip(0.0, 100.0)
    if color_mode != "relative":
        raise ValueError(f"Unsupported heatmap color mode: {color_mode}")
    minimum = float(raw.min()) if len(raw) else 0.0
    maximum = float(raw.max()) if len(raw) else 0.0
    if maximum <= minimum:
        positions = pd.Series(50.0, index=raw.index)
    else:
        positions = (raw - minimum) / (maximum - minimum) * 100.0
    if sequential:
        lower, upper = _SEQUENTIAL_BAND
        positions = lower + positions * (upper - lower) / 100.0
    return positions


def _cell_ink(rgb: str) -> str:
    """Pick black or white text by relative luminance, independent of the app theme."""
    channels = [c / 255 for c in unlabel_rgb(rgb)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    luminance = sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722), strict=True))
    return "#000" if luminance > 0.179 else "#fff"


def heatmap_table(sectors: pd.DataFrame, mode: str) -> str:
    """Semantic table with fixed-width cells so labels never collide on a phone."""
    cells = []
    for key in METRIC_COLUMNS:
        scale = _HEATMAP_COLOR_SCALES[mode][key]
        raw = pd.to_numeric(sectors[key], errors="coerce")
        valid = raw.dropna()
        positions = heatmap_color_values(valid, mode, sequential=scale in _SEQUENTIAL_SCALES)
        colors = sample_colorscale(scale, (positions / 100).tolist()) if len(valid) else []
        colored = iter(colors)
        column = []
        for value in raw:
            if pd.isna(value):
                column.append('<td>—</td>')
            else:
                rgb = next(colored)
                column.append(f'<td style="background:{rgb};color:{_cell_ink(rgb)}">{value:.1f}</td>')
        cells.append(column)

    labels = "".join(f'<th scope="col">{METRIC_LABELS[key]}</th>' for key in METRIC_COLUMNS)
    rows = []
    for sector, values in zip(sectors["sector"], zip(*cells, strict=True), strict=True):
        rows.append(f'<tr><th scope="row">{escape(str(sector))}</th>{"".join(values)}</tr>')
    return (
        '<div class="sector-matrix" role="region" aria-label="Sector heatmap" tabindex="0">'
        '<table><thead><tr><th scope="col">Sector</th>' + labels + '</tr></thead>'
        '<tbody>' + "".join(rows) + '</tbody></table></div>'
    )


def render_sector_heatmap(sector_df: pd.DataFrame, color_mode: str = "relative") -> None:
    st.html(heatmap_table(sector_df, color_mode))
    basis = "within each displayed column" if color_mode == "relative" else "on the 0–100 scale"
    st.caption(
        f"Color shows position {basis}. Numbers are raw scores. "
        "High values: green for optimism, blue for attention, red for the other four metrics."
    )
