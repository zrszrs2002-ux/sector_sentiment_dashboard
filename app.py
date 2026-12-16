import hmac
import os
from pathlib import Path

import streamlit as st


def bridge_streamlit_secrets() -> None:
    # With no secrets present, avoid forcing Streamlit's missing-file error.
    # Some Windows sandbox paths contain braces, which its formatter interprets as keys.
    if not any(Path(name).expanduser().exists() for name in st.get_option("secrets.files")):
        return
    try:
        for key, value in st.secrets.items():
            os.environ.setdefault(str(key), str(value))
    except FileNotFoundError:
        return
    except Exception as exc:  # Streamlit uses its own missing-secrets exception.
        if exc.__class__.__name__ == "StreamlitSecretNotFoundError":
            return
        raise


bridge_streamlit_secrets()

st.set_page_config(
    page_title="财经速读 · Market Desk",
    layout="wide",
)

from src.config import LLM_MODEL_BRIEF_CANDIDATES, get_demo_pin
from src.data_loader import DEMO_DATA_LABEL, REAL_DATA_LABEL, has_real_articles
from src.brief_generator import generate_daily_brief
from src.daily_run import STATUS, scan
from src.model_replay import REPLAY_PATH
from src.reading_ui import display_status
from src.ui_helpers import render_cutoff_selector


BASE_DIR = Path(__file__).resolve().parent
st.html(BASE_DIR / "src" / "dashboard.css")


@st.fragment(run_every=60)
def follow_local_scans():
    """Pick up scheduler updates without a browser reload or a network call."""
    try:
        stamp = STATUS.stat().st_mtime_ns
    except OSError:
        stamp = 0
    previous = st.session_state.get("last_scan_stamp", stamp)
    st.session_state["last_scan_stamp"] = stamp
    if previous != stamp:
        st.rerun()


if os.getenv("DASHBOARD_LOCAL") == "1":
    follow_local_scans()

st.sidebar.subheader("数据与阅读", anchor=False)

real_available = has_real_articles()
source_options = [REAL_DATA_LABEL, DEMO_DATA_LABEL]
if "data_source_mode" not in st.session_state:
    st.session_state["data_source_mode"] = REAL_DATA_LABEL if real_available else DEMO_DATA_LABEL
if st.session_state["data_source_mode"] not in source_options:
    st.session_state["data_source_mode"] = REAL_DATA_LABEL if real_available else DEMO_DATA_LABEL
if not real_available and st.session_state["data_source_mode"] == REAL_DATA_LABEL:
    st.session_state["data_source_mode"] = DEMO_DATA_LABEL
if not real_available:
    st.sidebar.warning("No readable real-news archive. Fetch latest news, then switch to Real news.")

st.sidebar.radio(
    "新闻来源",
    source_options,
    index=source_options.index(st.session_state["data_source_mode"]),
    key="data_source_mode",
    horizontal=True,
    help="Real news comes from RSS and is the primary data source; Demo data is only "
    "for offline fallback and testing.",
)

if st.session_state["data_source_mode"] == REAL_DATA_LABEL:
    if REPLAY_PATH.is_file():
        st.sidebar.radio("情绪口径", ["FinBERT", "采集存档"], key="score_view", horizontal=True,
                         help="FinBERT 用同一版本重读全部标题和摘要。采集存档保留旧引擎结果。")
    if st.sidebar.button("刷新真实新闻", type="primary", icon=":material/refresh:", width="stretch"):
        with st.spinner("抓取新闻、归并事件、复核模型…"):
            try:
                result = scan()
            except Exception as exc:
                st.sidebar.warning(f"扫描未完成（{type(exc).__name__}），已保留存档。")
            else:
                st.session_state["last_scan_stamp"] = STATUS.stat().st_mtime_ns
                if result["status"] == "ok":
                    st.sidebar.success(f"已新增 {result['new_record_count']} 篇，未调用简报 API。")
                else:
                    st.sidebar.warning("未收到可用新闻，保留原存档。")
    display_status()

render_cutoff_selector(st.session_state["data_source_mode"])

st.sidebar.caption(f"简报模型 · {LLM_MODEL_BRIEF_CANDIDATES[0]}")
if st.sidebar.button("重新生成简报", icon=":material/article:", width="stretch"):
    st.session_state["confirm_force_brief"] = True

if st.session_state.get("confirm_force_brief"):
    if st.session_state.get("replay_as_of"):
        st.sidebar.info("Regeneration uses current news, not the selected historical cutoff.")
    st.sidebar.warning(
        f"仅使用 {LLM_MODEL_BRIEF_CANDIDATES[0]} 重新生成，可能产生 API 费用。"
        "调用失败时保留原稿。"
    )
    demo_pin = get_demo_pin()
    pin_matches = True
    if demo_pin:
        entered_pin = st.sidebar.text_input("Access PIN", type="password", key="force_brief_pin")
        pin_matches = hmac.compare_digest(entered_pin, demo_pin)
    if st.sidebar.button("确认生成（可能计费）"):
        if demo_pin and not pin_matches:
            st.sidebar.error("Incorrect access PIN; brief generation was not called.")
        else:
            with st.spinner("Regenerating the daily market brief..."):
                try:
                    result = generate_daily_brief(
                        source_mode=st.session_state.get("data_source_mode", REAL_DATA_LABEL),
                        force=True,
                        primary_only=True,
                    )
                except (OSError, ValueError) as exc:
                    result = {"status": "failed", "message": f"Brief generation failed: {exc}"}
            st.session_state["confirm_force_brief"] = False
            if result.get("status") == "generated":
                st.sidebar.success(result.get("message", "Brief generated."))
            else:
                st.sidebar.warning(result.get("message", "Brief was not generated."))
    if st.sidebar.button("取消生成"):
        st.session_state["confirm_force_brief"] = False

st.sidebar.caption("FinBERT 评估文本情绪，Luna 撰写简报。刷新新闻不会生成付费简报。")
st.sidebar.divider()
st.sidebar.caption("新闻情绪仅供研究，不是价格走势或投资建议。")

pages = {
    "MARKET DESK": [
        st.Page(
            BASE_DIR / "pages" / "1_Market_Overview.py",
            title="财经速读",
            icon=":material/dashboard:",
            default=True,
        ),
        st.Page(
            BASE_DIR / "pages" / "2_Sector_Comparison.py",
            title="板块比较",
            icon=":material/analytics:",
        ),
        st.Page(
            BASE_DIR / "pages" / "3_Sector_Detail.py",
            title="板块追踪",
            icon=":material/troubleshoot:",
        ),
        st.Page(
            BASE_DIR / "pages" / "4_Article_Explorer.py",
            title="新闻检索",
            icon=":material/article:",
        ),
        st.Page(
            BASE_DIR / "pages" / "5_Evaluation.py",
            title="评估与标注",
            icon=":material/fact_check:",
        ),
        st.Page(
            BASE_DIR / "pages" / "6_Model_Lab.py",
            title="模型实验室",
            icon=":material/science:",
        ),
    ],
}

selected_page = st.navigation(pages, expanded=True)
selected_page.run()
