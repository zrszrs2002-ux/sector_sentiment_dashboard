"""Local model diagnostics and a blind annotation loop, isolated from the public archive."""
import pandas as pd
import streamlit as st

from src.calibration import run_experiment, shadow_preview
from src.config import ANNOTATION_BLIND_PATH, FINBERT_REVISION
from src.data_loader import REAL_DATA_LABEL
from src.finance_scope import financial_frame
from src.model_replay import REPLAY_PATH, read_scores, replay
from src.reader import combined_labels, review_queue
from src.reading_ui import local_mode, reader_state, remember
from src.ui_helpers import load_dashboard_history, markdown_article_link


st.title("模型实验室")
st.caption("仅使用真实新闻和人工标签。重新训练轻量分类层，不修改 FinBERT 主干、原始标签、线上分数或历史简报。")
if not REPLAY_PATH.exists():
    st.info("尚未建立 FinBERT 重读缓存。在项目环境运行 python -m src.daily_run --offline，或刷新真实新闻。")
    st.stop()

frame = load_dashboard_history(REAL_DATA_LABEL, evaluation=True)
if frame.attrs.get("scoring_view") != "FinBERT":
    try:
        frame = replay(frame, read_scores(frame))
    except (OSError, ValueError, KeyError):
        st.warning("缓存与当前新闻未完全匹配。重新扫描后再进行实验。")
        st.stop()
if not ANNOTATION_BLIND_PATH.exists():
    st.info("缺少初始人工标注批次。请先到评估页准备标注文件。")
    st.stop()

local = reader_state().get("labels", {})
try:
    original = pd.read_csv(ANNOTATION_BLIND_PATH, dtype=str, keep_default_na=False)
    labels = combined_labels(frame, original, local)
except (OSError, ValueError, KeyError) as exc:
    st.error(f"无法对齐标注：{exc}")
    st.stop()

review, score, mistakes = st.tabs(["盲标工作台", "调优对照", "误差复盘"])
with review:
    st.subheader("读一条，标一条")
    st.caption("只判断这篇报道表达的情绪，不预测价格。一个事件仅抽一篇，标注前不展示预测。")
    strategy = st.radio("选样", ["随机抽样", "低置信度优先"], horizontal=True)
    skipped = st.session_state.get("lab_skipped", [])
    chosen = review_queue(financial_frame(frame), list(labels.article_id) + skipped, uncertain=strategy != "随机抽样")
    if chosen.empty:
        st.info("没有尚未标注的事件。")
    else:
        row = chosen.iloc[0]
        article = str(row.article_id)
        with st.container(border=True):
            st.markdown(f"#### {markdown_article_link(row.title, row.url)}")
            if pd.notna(row.summary) and row.summary:
                st.text(row.summary)
            else:
                st.caption("仅有标题")
            with st.container(horizontal=True):
                for label, name in [("negative", "负向"), ("neutral", "中性"), ("positive", "正向")]:
                    st.button(name, key=f"label_{label}_{article}", on_click=remember,
                              args=("labels", article, f"{label}:{row.input_key}"))
                if st.button("不确定，跳过", key=f"skip_{article}"):
                    st.session_state["lab_skipped"] = skipped + [article]
                    st.rerun()
    st.caption(f"新增人工标注 {len(local)} 条 · " + ("保存在本地数据库，独立于原始批次。" if local_mode() else "仅本次会话可用。"))
    if local:
        recent = frame[frame.article_id.isin(local)][["article_id", "title"]].copy()
        recent["label_sentiment"] = recent.article_id.map(lambda k: local[k].split(":")[0])
        with st.expander("核对与撤回新增标注"):
            target = st.selectbox("撤回哪条", recent.article_id.tolist(),
                                  format_func=lambda k: recent.set_index("article_id").loc[k, "title"])
            st.button("撤回此条", on_click=remember, args=("labels", target, ""))
            st.download_button("导出新增标注", recent[["article_id", "label_sentiment"]].to_csv(index=False),
                               file_name="new_labels.csv", mime="text/csv")

with score:
    st.subheader("与未调优的 FinBERT 比较")
    strategy_name = st.radio("训练目标", ["类别平衡", "按样本频率"], horizontal=True)
    try:
        result = run_experiment(frame, labels, balanced=strategy_name == "类别平衡")
    except (KeyError, ValueError) as exc:
        st.info(f"本次不拟合：{exc}")
        st.stop()
    st.caption(f"{len(frame):,} 篇已验证推理 · {len(result.predictions)} 条有效情绪标签 · "
               f"{result.group_count} 个独立组 · ProsusAI/finbert @ {FINBERT_REVISION[:8]}")
    st.markdown("**五折组外预测**　准确率、Macro F1 越高越好；Brier 和对数损失越低越好。")
    names = ["原始 FinBERT", "分类层调优", "温度校准"]
    def table(metrics):
        display = metrics.copy()
        display["Model"] = names
        return display.rename(columns={"Model":"方案", "Accuracy":"准确率", "Log loss":"对数损失",
                                     "negative recall":"负向召回", "neutral recall":"中性召回",
                                     "positive recall":"正向召回", "Train":"训练", "Later":"验证"})
    report = table(result.metrics)
    st.dataframe(report.iloc[:, :5].round(4), width="stretch", hide_index=True)
    st.markdown("**召回率**　每类新闻中有多少被正确识别？")
    recalls = ["负向召回", "中性召回", "正向召回"]
    st.dataframe(report[["方案", *recalls]], hide_index=True, width="stretch",
                 column_config={col: st.column_config.ProgressColumn(col, min_value=0, max_value=1, format="%.3f")
                                for col in recalls})
    change = report.loc[1, recalls].astype(float) - report.loc[0, recalls].astype(float)
    if change.min() < 0:
        st.warning(f"分类层的{change.idxmin()}下降 {-change.min()*100:.1f} 个百分点。仅作对照，未自动上线。")
    else:
        st.info("结果来自开发样本，仅作对照。需要独立的新标注批次再决定是否切换。")
    st.markdown("**时间外推检查**　按发布时间和采集时间中较晚者切分，剔除跨界事件。")
    if result.forward.empty:
        st.caption("时间或类别覆盖不足。")
    else:
        st.dataframe(table(result.forward).round(4), width="stretch", hide_index=True)
    preview = shadow_preview(frame, result)
    if not preview.empty:
        st.markdown("**如果现在切换模型，新闻分类会怎样变化？**")
        st.caption("取最近最多 500 篇未参与训练的报道，排除已标事件。这里只比较分类分布，不代表准确率。")
        st.dataframe(preview.round(3), width="stretch", hide_index=True)
    with st.expander("训练方法与每折详情"):
        st.write("同事件、同链接或标题归一化相同的报道归入一个组。外层五折检验，内层三折选择正则化强度。"
                 "温度校准按各训练折的对数损失选择温度，不改变最高概率类别。"
                 "分层样本、主动选样与重复调试都可能导致偏差，这不是独立测试集。")
        st.caption(f"全量重拟合：正则化 {result.strength:g} · 温度 {result.temperature:g}。"
                   "这里的指标没有使用全量重拟合结果。")
        st.dataframe(result.folds.round(4), hide_index=True, width="stretch")

with mistakes:
    out = result.predictions.join(frame.set_index("article_id")[["title", "sector"]])
    raw_ok, tuned_ok = out.raw.eq(out.truth), out.tuned.eq(out.truth)
    cases = {"调优后变错": raw_ok & ~tuned_ok, "调优后纠正": ~raw_ok & tuned_ok, "两者都错": ~raw_ok & ~tuned_ok}
    pick = st.radio("筛选案例", list(cases), horizontal=True)
    rows = out[cases[pick]].sort_values("tuned_confidence", ascending=False)
    st.caption(f"共 {len(rows)} 条 · 按分类层组外预测置信度排序")
    st.dataframe(rows[["title","truth","raw","tuned","tuned_confidence","sector","fold"]].rename(columns={
        "title":"新闻", "truth":"人工标签", "raw":"原始", "tuned":"调优后", "tuned_confidence":"调优置信度",
        "sector":"板块", "fold":"折次"}).round(3), hide_index=True, width="stretch")
