# Financial News Monitor & Sector Sentiment Dashboard [English](./README.md) | [简体中文](./README.zh-CN.md)

The workbench focuses exclusively on financial markets, macro policy, corporate performance, credit and financial regulation in Chinese and English. General news requires explicit financial relevance. It prioritizes events for review rather than inferring population opinion from headlines.

### Monitor workflow

- US nonfarm payrolls, CPI and PPI have two free statistical delivery paths, the BLS public API and St. Louis Fed FRED. Both use BLS observations. `python -m src.monitor_scan --macro` checks these data only. `python -m src.release_watch --require-original` keeps missing press releases visible even after series-based backfill. See [sources and validation](docs/us_macro.md).

- Start the Windows dashboard as before. Use **快速采集** for a one-shot public metadata scan or **开启分级值守** for this local server's lifetime. Alternatively, run **持续采集.cmd** (`python -m src.monitor_scan --watch`) in a separate console. Ctrl+C stops that loop. Polling adapts to the source, trading session and release calendar; intervals are not latency guarantees. Existing scheduled tasks are unchanged.
- Inspect **覆盖核对** for missing scheduled releases and stale or overdue subscriptions, P1 evidence, changes since the previous poll, publication vs. discovery times, and volume shifts across eight dimensions. Reviews reopen on new coverage. Alerts are logged locally; no messages are sent. Source diversity is not verification.
- **完整采集与模型复核** and `python -m src.daily_run` drain eligible English reports into the existing model pipeline. Neither quick capture nor that command invokes paid generation. See the [monitor runbook and benchmark](docs/monitoring.md).

## 1. Project Overview

This project is a public financial-news sentiment monitoring tool designed for daily tracking. It extracts titles, summaries, URLs, publication timestamps, feed sources, and actual publishers from financial RSS feeds. Full text is selectively retrieved only for high-value articles and is used solely for model analysis. After company, ticker, and sector mapping; topic and risk tagging; optional FinBERT or lexicon-based sentiment analysis; event-level clustering; and six-dimensional metric aggregation, the results are presented in a Streamlit dashboard at both market and sector levels.

Disclaimer: This system automatically analyzes market sentiment from public financial news. Its output is for research purposes only and does not constitute investment advice. Investing involves risk, and all decisions should be made independently.

Real news is the primary data source. Demo data is retained only as an offline fallback, testing scaffold, and UI demonstration sample. The current version includes an optional FinBERT wrapper. If its dependencies or model are unavailable, the system falls back to the offline lexicon sentiment engine and displays an explanatory message in the sidebar or command line.

### Market Desk and Model Lab

The new reading desk puts a deduplicated, filterable queue before the analytics. Windows launcher sessions save read state, bookmarks, watched sectors and new blind judgments locally. Other deployments use session state. The daily brief stays independent: manual regeneration requires a completed primary response, not a fallback. The project `.env` can supply `OPENAI_API_KEY` and a proxy; never commit credentials.

After local model setup, run `python -m src.daily_run` for RSS, incremental FinBERT replay and shadow evaluation without paid generation. With a cached model, `python -m src.daily_run --offline` uses archived news only. Add `--rebuild` to discard prediction reuse. Model Lab trains a small calibration head, not the encoder, and compares grouped out-of-fold and later-window results. It does not deploy candidates automatically. See [design, validation and runbook](docs/market_desk.md).

### r5 · Reading the dashboard

- The bundled archive works without downloading a model or supplying an API key. When upgrading an existing environment, rerun the installer in section 6 for locking and compatible web dependencies.
- The overview separates 30-day coverage and 24-hour readings. Changes compare adjacent equal-length windows, open on the left and closed on the right. Articles collected after each cutoff are excluded. Missing baselines are not zeros. Seven-day positions require seven consecutive prior windows. The replay uses current rules and retained clusters; it is not a point-in-time trading backtest.
- Article details show mapping basis, risk evidence and the sentiment engine when known. Feed tickers are weak hints. New inference deduplicates repeated summaries and headlines. Rule replay preserves old model probabilities and event IDs; unrecorded engines are marked unknown.
- In Real news mode, Evaluation compares saved predictions with the current rules. The stratified development sample is not a holdout. Check per-class support and recall alongside risk macro F1. New FinBERT samples exclude known lexicon fallbacks.
- Offline regression suite: `python -m unittest discover -s tests -q`. Feed outages and generation calls are simulated; page tests use Streamlit AppTest.

### From a change to the underlying reports

1. **Choose a clock.** In Real news, **Analysis cutoff** offers the last usable observation of each UTC collection day. Automatic prefers live coverage and labels stale archives. An explicit selection excludes later arrivals even in full history and looks up the most recent brief whose data window and publication both ended by that time. Browsing does not run the collector or generate a brief.
2. **Read the overview.** The 24-hour sector bars show optimism minus fear; hover for article and event counts. The 30-day profile includes only the five sector averages. Market attention is a separate 24-hour reading. When available, a toggle compares with a prior non-overlapping collection. The elapsed hours are explicit; this is not a daily change and never affects published briefs.
3. **Compare sectors.** Sector Comparison defaults to adjacent seven-day windows and also supports 24 hours or 30 days. Pick a metric and minimum event count. Bars show current scores and diamonds show comparable earlier scores. The filter does not recalculate ranks. Changes require enough events in both windows and, for attention, the same calculation method.
4. **Inspect the reporting.** Choose a sector, then **View evidence → Open articles**. Risk evidence defaults to the highest-weight representative per event. Disable grouping to inspect other reports. Use **Clear sector focus** in the explorer to remove the window and sector constraint. The trend respects the cutoff and original snapshot lookbacks; lines break at missing days, uncovered sectors and revision changes.
5. **Check model quality.** Evaluation uses the annotation batch independently of replay. Its paired comparison resamples the same observations 1,000 times within sector × predicted sentiment strata (pooled if the fields are unavailable). The 2.5th–97.5th percentiles describe within-sample variation, not generalization. Calibration error weights absolute confidence gaps by bin size. Missing, out-of-range or improperly normalized probabilities beyond three-decimal rounding tolerance are excluded from calibration only.

## 2. Features

- Market Overview: displays market-level six-dimensional metrics, a sector heatmap, the daily brief, and event-collapsed Top Market Drivers. Each event can be expanded to show all related coverage. Unmapped macro news is included in the Market Brief and Top Drivers but is not allocated to sector aggregates.
- Sector Comparison: compares Optimism, Fear, Uncertainty, Attention, Disagreement, and Risk Intensity across 11 GICS-style sectors.
- Sector Detail: shows a sector radar chart, trend framework, key companies, topics, evidence sentences, and high-risk news.
- Article Explorer: search titles, tickers, companies, topics or event IDs and combine UTC dates, sectors, risks, publishers and feeds. Empty filters include all; a single date selects one day. Grouping happens after filtering, with matching reports expandable. Browse 12 cards per page or switch to the full table.
- Evaluation: provides a 300-item stratified blind-labeling workflow, an all-neutral/lexicon/FinBERT three-way classification comparison, confusion matrices, risk and evidence metrics, FinBERT calibration, and error analysis. Descriptive comparisons of the six-dimensional formulas remain in a separate section.
- RSS collection: 54 active financial definitions in `data/rss_sources.json` expand to 96 subscriptions (22 regular priority) with the current ticker list. Per-feed limits are ceilings, not expected volume.

Heatmaps on Market Overview and Sector Comparison use continuous color scales by mode. In relative mode, Optimism uses `Greens`, Attention uses `Blues`, and the remaining caution-oriented metrics use `RdYlGn_r`, where higher values trend red. In absolute mode, Optimism remains `Greens`, Attention remains `Blues`, Fear uses `Reds` for a clear green/red contrast, and Uncertainty, Disagreement, and Risk Intensity continue to use `RdYlGn_r`.

## 3. Data Sources and Storage

The RSS layer reads only the title, summary, URL, publication timestamp, feed name, and the entry's `source/publisher`. If `publisher` is missing, the feed name is used as a fallback. `content` always retains the RSS summary. Full text is selectively retrieved for high-value articles from the current day and stored in `body_text`; it is used only for model analysis and is never displayed in the UI. Full-text requests are disabled in configuration for paywalled or aggregator redirect sources such as MarketWatch, Google News, Fortune, Business Insider, and NYT, which remain headline-feed sources only.

Financial newsrooms, central banks, regulators and targeted market searches feed `data/monitor/finance.sqlite` (local, not versioned). The first capture imports only relevant items from active sources in the earlier inbox, never old alert history. Chinese articles are monitor-only.

Primary data files:

- `data/raw_articles.csv`: cumulative raw real-news data collected from RSS. Repeated runs append data, while duplicate URL/title pairs merge ticker, company, publisher, and source context.
- `data/rss_sources.json`: RSS source definitions, source types, enabled state, per-source limits, source-quality weights, and full-text permission policies.
- `data/real_processed_articles.csv`: real news after preprocessing, deduplication, mapping, tagging, sentiment analysis, and scoring.
- `data/fulltext_cache.json`: permanent cache of full-text requests. Both successful retrievals and failed attempts are recorded. The same article ID, URL, or normalized title is not requested again.
- `data/demo_articles.csv`: locally generated raw demo samples.
- `data/processed_articles.csv`: processed demo samples.
- `data/error_records.csv`: degraded records for individual article-processing failures, preventing a single bad item from stopping the batch pipeline.
- `data/sector_daily_scores.csv`: daily sector snapshots. `baseline` and `enhanced` formula versions are stored separately for each day, with `pipeline_revision` recording semantic revisions. Revision r4 adds raw event-count and publisher-count fields.
- `data/market_daily_scores.csv`: daily market snapshots, with the same dual formula-version writes and pipeline revision as sector snapshots.
- `data/backups/`: automatic backups created before CSV writes. The system writes to a temporary file, backs up the previous file, and performs an atomic replacement to reduce overwrite and corruption risk. By default, the 10 most recent backups are retained for each source file. Backups stay local and are not tracked by Git.

RSS feeds usually expose only the most recent few days. A 30-day trend requires the collector to run continuously over time, so sparse trend charts are expected shortly after real-news mode is first enabled.

## 4. Data Dictionary Additions

- `agg_weight`: `time_weight * relevance_weight * dedup_factor * source_weight`. The file stores collection-time weights. The dashboard, snapshots and briefs recompute time decay as `exp(-(cutoff - publication) / 72 hours)` without overwriting the archive.
- `source_weight`: source-quality prior from `rss_sources.json`. Major direct sources usually use `1.0`, while aggregators and smaller sources use `0.8-0.95`. When duplicate articles are merged across feeds, the maximum value is retained. These weights remain subject to calibration against human annotations.
- `publisher`: actual publisher from the RSS entry, falling back to the feed name when absent. This allows aggregator feeds such as Google News to preserve the original publisher where available.
- `event_id`: at cluster creation the ID comes from the highest-weight representative. Incremental refreshes preserve IDs for unchanged groups even when weights change. The displayed representative is selected independently using current weights.
- `source_count`: number of distinct `publisher` values in an event cluster. All articles with the same `event_id` share the same value.
- `body_text`: full text extracted by Trafilatura, used only for model analysis and offline evaluation and never displayed in the UI.
- `content_level`: either `summary` or `fulltext`, used during the second sprint to compare summary-based and full-text signals.
- `rescored`: whether sentiment, evidence sentence, risk, and topic processing has been rerun after full-text retrieval.
- `pipeline_revision`: semantic revision of the daily snapshot pipeline. `r1` is the early pipeline, `r2` adds the risk-formula and clustering guards, `r3` adds multi-source publishers and source weights, and `r4` adds the Tier-A Fear/Risk/Disagreement formulas and snapshot-count columns. Multiple revisions for the same day coexist under a composite key so trend discontinuities remain auditable. `r5` adds explicit window cutoffs, source-specific event counts and updated sector/risk rules.
- `event_count` / `publisher_count`: deduplicated event count and independent publisher count in a daily sector snapshot. Historical rows before r4 retain null values. These fields accumulate from r4 onward for a future three-component Attention ECDF and within-sector historical percentile display.
- `b_bull` / `b_bear`: normalized sentence-level matches for bullish and bearish stance terms.
- `g_growth` / `s_shock`: normalized sentence-level matches for growth themes and market panic or risk-off reactions. `s_shock` is retained for CSV compatibility, while its actual vocabulary now comes from `panic_keywords.json`.
- `k_unc`: normalized sentence-level score from the expanded uncertainty dictionary.
- `entropy_norm`: FinBERT three-class probability entropy divided by `log(3)`, producing a 0-1 score.
- `attention_weight`: retained field fixed at 0. Attention is calculated at sector level from article volume and has no article-level meaning.
- `disagreement_input`: row-level copy of `sentiment_score` retained as the input to sector disagreement. The default aggregation computes weighted pairwise absolute distance directly from it.
- `time_parse_error`: fallback reason recorded when the publication or collection timestamp cannot be parsed.
- `processing_error`: exception summary recorded when an article fails processing; the row is emitted in a low-weight degraded form.

## 5. Six-dimensional Metrics

### 5.1 Components and Dictionaries

Growth, panic, bullish/bearish stance, and uncertainty components share a sentence-level matching function: `K = min(matched sentence count / total sentence count * 3, 1)`. The coefficient `3` is configured through `KEYWORD_SENTENCE_SCORE_MULTIPLIER`. Fear's `S_shock` now reads from `panic_keywords.json` and covers only reactions such as panic selling, risk-off behavior, and flight to safety. Risk events such as defaults, investigations, and recessions no longer enter Fear a second time. `positive_direction_blockers.json` blocks growth or bullish matches when the same sentence contains opposing modifiers such as `slows`, `misses`, `cut`, `weak`, or `decline`. `shock_keywords.json` is retained as an audit grouping for risk events but is no longer used by Fear.

The uncertainty vocabulary merges the original list with currently active Uncertainty terms from the University of Notre Dame [Loughran-McDonald Master Dictionary](https://sraf.nd.edu/loughranmcdonald-master-dictionary/). Citation: Loughran, T. and McDonald, B. (2011), [When Is a Liability Not a Liability? Textual Analysis, Dictionaries, and 10-Ks](https://ssrn.com/abstract=1331573), *Journal of Finance*, 66(1), 35-65. The merged `k_unc` vocabulary contains 302 unique terms.

### 5.2 Article-level Formulas

Let `p_pos/p_neu/p_neg` be the FinBERT probabilities and `H_norm = -sum(p * log(p)) / log(3)`. `ACTIVE_WEIGHTS` currently points to Enhanced:

- Optimism: `100 * clip(0.7*p_pos + 0.2*B_bull + 0.1*G_growth, 0, 1)`.
- Fear: `100 * clip(0.7*p_neg + 0.2*B_bear + 0.1*S_panic, 0, 1)`. Its technical meaning is narrowed to downside and risk-off pressure and is separated from event-risk severity. The persisted field name remains `s_shock`.
- Uncertainty: `100 * clip(0.4*p_neu + 0.3*H_norm + 0.3*K_unc, 0, 1)`.

Baseline uses the same functions with weights `1/0/0`, `1/0/0`, and `0.6/0.4/0`. The three probabilities and all six components are persisted to the processed CSV, so weight changes and ablations require arithmetic recomputation only, without rerunning FinBERT or dictionary matching. `BASELINE_WEIGHTS`, `ENHANCED_WEIGHTS`, and `ACTIVE_WEIGHTS` are centralized in `src/config.py`; a one-step rollback only requires pointing `ACTIVE_WEIGHTS` to the baseline group.

### 5.3 Sector-level Formulas

- Optimism / Fear / Uncertainty: `agg_weight`-weighted article means.
- Attention cold start: cross-sectional rank percentile of seven-day weighted sector article volume `N = sum(agg_weight)`, calculated as `100 * (rank - 0.5) / 11`, with average ranks for ties.
- Attention Enhanced: after a sector accumulates at least `ATTENTION_MIN_HISTORY_DAYS = 30` snapshot days, it automatically switches to `100 * clip(0.7*ECDF_hist(N) + 0.3*ECDF_hist(Growth), 0, 1)`. `Growth` is measured relative to the recent seven-day average weighted article volume. Sectors with insufficient history remain on the cold-start path and are identified in comparison notes. The Baseline historical path uses `1.0*ECDF_hist(N) + 0.0*ECDF_hist(Growth)`.
- Disagreement: the default threshold-free method calculates `100 * sum(i<j) w_i*w_j*|s_i-s_j| / (DISAGREEMENT_PAIRWISE_NORMALIZATION * sum(i<j) w_i*w_j)`, with a current normalization coefficient of 2.0. Fewer than two articles produce 0. `DISAGREEMENT_METHOD="legacy_std_mix"` restores the previous weighted-standard-deviation and PolarityMix method for ablation. The normalization coefficient remains subject to human-label calibration.
- Risk Intensity: 0 when no risk is matched. Each matched category first receives sentence density `r_k = min(matched sentence count / total sentence count * 3, 1)`, then `q_k=(v_k/5)*r_k`. The default article-level combination is `100*(1-product(1-q_k))` with `RISK_COMBINE="noisy_or"`; `sum` is retained as the legacy ablation option. At sector level, the highest-`agg_weight` representative for each `event_id` is selected to prevent duplicate event coverage from being counted repeatedly. The aggregate is then `0.7 * weighted mean + 0.3 * weighted P90`; with fewer than three events, the mean replaces P90.
- The macro-risk dictionary treats recession, stagflation, and hard landing as strong triggers. Weak signals such as inflation, economic slowdown, and consumer weakness require at least two distinct matches in the same article. This threshold is controlled by the dictionary-level `min_distinct_hits` setting and prevents broad terms such as `market`, `economy`, or `growth` from generating widespread false positives.

All Enhanced weights above are expert priors and are marked with TODOs in `config.py`. Formal ablation and sensitivity analysis use the human-annotation workflow. Daily sector and market snapshots store Baseline and Enhanced results separately by `formula_version`; trend charts and LLM briefs read only `ACTIVE_FORMULA_VERSION`.

The market radar averages only covered sectors equally for five dimensions. Sector ranks always average 50 at cold start, so market Attention instead ranks the latest 24-hour distinct event count against at least 30 earlier daily counts from the same source and pipeline revision (ties receive half credit). Until available, it is missing, not 0 or 50. Daily sector changes compare within-window 24-hour ranks, not the dashboard’s 7-day volumes.

## 6. Local Setup

On Windows, after setup, double-click **启动看板.cmd** in the project root. It prefers the project `.venv`, binds to `127.0.0.1:8501` or a free local port, and opens the browser once healthy. Repeated launches reuse this checkout’s server. Keep the console open; press Ctrl+C or run **停止看板.cmd** to stop it. Launching only reads local data.

```bash
cd sector_sentiment_dashboard
python setup_env.py
streamlit run app.py
```

`setup_env.py` automatically detects an NVIDIA GPU. It installs the CUDA build of torch when a GPU is available and the CPU build otherwise. If an existing local GPU-enabled torch installation is detected, torch installation is skipped to avoid overwriting it. The script reads the cloud base list in `requirements.txt` and the local feature add-ons in `requirements-full.txt`, excludes the cloud CPU torch and transformers entries, and then installs versions suitable for the local environment. The add-on list currently pins `sentence-transformers==5.6.0` for event embedding clustering.

Do not run `pip install -r requirements.txt` for local setup because that file pins the cloud CPU build of torch and may overwrite a working local GPU build.

FinBERT uses two-stage loading by default: it first reads the `ProsusAI/finbert` cache in strict local mode and starts immediately on a cache hit. Only a cache miss permits an online download. Download or model-loading failures automatically fall back to the lexicon engine.

FinBERT settings are centralized in `src/config.py`:

- `SENTIMENT_DEVICE = "auto"`: accepts `auto/cuda/cpu`; `auto` uses CUDA when `torch.cuda.is_available()` is true.
- `FINBERT_LOCAL_FILES_ONLY`: defaults to `auto`, reading the cache first and downloading only after a miss. Set it explicitly to `1` for strict offline mode with no download retry.
- `FINBERT_BATCH_SIZE`: read from the environment at runtime and defaults to `32`. A value of `8` is recommended in the cloud to reduce peak CPU memory.
- `HF_TOKEN`: optional Hugging Face token passed to tokenizer and model download requests to reduce rate-limit risk on shared outbound IP addresses.
- `FINBERT_REVISION`: pinned to `4556d13015211d73dccd3fdd39d39232506f3e43` so local and cloud environments use identical weights instead of silently following upstream `main`.
- Label mapping is resolved dynamically from `model.config.id2label` and tested at startup to prevent silent swaps between `negative` and `neutral` probabilities.

Collect real RSS news from the command line:

```bash
python -m src.news_collector
```

For a full scan without brief generation use **完整采集与模型复核**. Demo is selected if neither a monitor database nor a readable archive exists. Quick capture can initialize the monitor without model downloads.

## 7. Cloud Deployment

Streamlit Community Cloud uses the project-root `requirements.txt`. It contains the CPU FinBERT dependencies but does not install `sentence-transformers`; cloud event clustering therefore uses the lexical Jaccard path automatically. `requirements-full.txt` contains the local embedding add-on, and local installation should always use `python setup_env.py` to protect a GPU-enabled torch installation.

Configure these values in Streamlit Community Cloud Secrets:

```toml
OPENAI_API_KEY = "your_replacement_api_key"
FINBERT_BATCH_SIZE = "8"
DEMO_PIN = "your_private_demo_pin"
# Optional: configure this if the shared Hugging Face outbound IP is rate-limited.
HF_TOKEN = "hf_your_optional_token"
```

`DEMO_PIN` protects the sidebar's **Regenerate Brief Now** operation from repeated use on a public demo, which could incur API costs. Never commit real keys or passwords to the repository.

`FINBERT_LOCAL_FILES_ONLY` does not need to be configured in the cloud. The default `auto` mode checks the cache first and, on a miss, downloads the approximately 440 MB `ProsusAI/finbert` model while displaying a waiting message. Download time depends on network and instance performance, and CPU inference is slower than a local GPU. If download or model loading fails, the system continues with the lexicon engine. Set the variable to `1` only for fully offline operation.

The Community Cloud container filesystem is ephemeral. RSS data, snapshots, historical briefs, and model caches created at runtime may disappear after sleep, restart, or redeployment. The public demo baseline is the committed content under `data/`. Use separate persistent storage if long-term real-news accumulation is required.

## 8. Current Limitations

- FinBERT is optional and falls back to the lexicon engine when its model cache or dependencies are unavailable.
- The event embedding threshold of `0.72` is a prior that still requires calibration. Articles about the same company and topic but different events may be merged incorrectly; this should be evaluated against labeled article pairs.
- RSS summaries may be short, so evidence quality depends on source-summary quality.
- Historical RSS entries without a stored publisher can only fall back to the previous feed name. Newly collected records prefer the actual publisher in the entry.
- Full-text retrieval depends on site robots rules, page structure, and anti-bot controls. Failures silently fall back to the summary and are cached permanently rather than retried automatically.
- Unmapped macro and market news currently appears mainly in Article Explorer and market-driver displays and is not forced into the 11 sector aggregates.
- The Evaluation module includes descriptive comparisons, annotation-based model evaluation, and weight sensitivity analysis. Additional ablation and significance testing remain future work.
- The project does not provide investment advice and is not intended for real-time trading.

## 9. Future Work

- Extend evaluation with formal ablation, significance testing, and additional annotation fields.
- Calibrate embedding and lexical thresholds against labeled event pairs and evaluate whether articles inside a cluster should be down-weighted.

## 10. Daily Market Brief and Scheduling

The system separates frequent collection from once-daily brief generation:

- Public feeds and release lists use up to 12 concurrent workers by default, with priority evidence committed first. Scheduled and manual refreshes share a file lock. No usable feeds means a nonzero CLI exit and no publication; duplicate-only responses remain valid. Old records get a versioned rules refresh, not a full model rerun.
- After summary processing, the system selects full-text candidates from the current UTC day: Top Driver candidates, articles with `|sentiment_score| >= 0.5`, articles with `risk_intensity >= 60`, or representatives of multi-article events. Each run handles at most 30 articles, waits at least one second between requests, uses a 10-second timeout, and does not retry failures. Successfully retrieved articles are rescored in a batch, today's snapshots are rewritten, and the brief gate runs last.
- Successful runs publish once after full-text processing. Daily scores record the 30-day UTC window, source, formula and pipeline revision. If the last 24 hours have no usable news, no new scores or brief are published. Old rows are retained. The trend picks one revision per day and separates incompatible revisions.
- `BRIEF_GENERATION_HOUR_LOCAL` gates one scheduled brief per local day **per source**. Real uses `data/latest_brief.md` and `data/briefs/`; Demo uses `data/latest_brief_demo.md` and `data/briefs/demo/`. Forced regeneration does not bypass the data-coverage check. No real brief is generated from Demo.
- The LLM brief uses the official OpenAI Python SDK and reads `OPENAI_API_KEY` from the environment. At runtime it attempts `gpt-6-luna` followed by `gpt-5.5`; `models.list()` is informational rather than a hard availability gate. A first HTTP 429 from the preferred model waits five seconds and retries once. If rate limiting persists, or the model is missing, unauthorized, at capacity, or temporarily unavailable, the next candidate is attempted. If every candidate fails, the key is absent, the SDK is unavailable, or another API error occurs, a rule-based template is used and the pipeline continues. Each generation logs candidate attempts, outcomes, the final model, and the reason, and writes that metadata into both the latest and dated brief. The AI brief is organized as Core View, Market Overview, Sector and Event Deep Dive, Risks and Tomorrow's Watch List, and Data Scope and Disclaimer, targeting 900-1,200 words. The page attribution displays the model that actually succeeded. Streamlit reads the saved brief for the selected source and never invokes the LLM API during page rendering.
- RSS covers only the most recent few days. Thirty-day trends require continuous collection, so sparse real-news trend charts are expected during the initial accumulation period.

Set the API key in PowerShell before enabling the LLM locally:

```powershell
$env:OPENAI_API_KEY="your_api_key"
```

Register a local-only Windows scan at 06:00, 12:00, 18:00 and 23:00 local time while logged in. The script refuses to replace an existing task by default:

```powershell
& .\scripts\setup_schedule.ps1
```

Inspect the task:

```powershell
Get-ScheduledTask -TaskName SectorSentimentRSSCollector
```

Remove the task:

```powershell
Unregister-ScheduledTask -TaskName SectorSentimentRSSCollector -Confirm:$false
```

## 11. Storage Tiers and Working-set Window

- `data/raw_articles.csv` is retained permanently for second-stage human-annotation sampling. When it exceeds 50 MB, the system logs a recommendation to migrate to SQLite; the current version does not perform that migration.
- The dashboard uses a rolling 30-day window. When the real archive has aged out, **Historical replay** anchors the view and event filter to its last recorded collection. Demo always uses its own archive clock. Article Explorer can load the entire history, including unscored rows. Replay never advances the real publication clock.
- Daily snapshot tables are not constrained by the working-set window and accumulate permanently.

## 12. Event-level Collapsing

- `EVENT_SIMILARITY_ENGINE = "embedding"` by default and uses `sentence-transformers/all-MiniLM-L6-v2`. Two articles are merged only when they are published within 48 hours, share at least one ticker, and have title-plus-summary cosine similarity of at least `0.72`. Unmapped articles without tickers use the stricter `0.82` threshold.
- If the embedding dependency, model, or inference path is unavailable, the system falls back to lexical matching. Content-word Jaccard thresholds are `0.40` for ticker-linked articles and `0.55` for Unmapped articles without tickers. Logs report the requested engine, actual engine, device, and fallback reason.
- Clustering uses union-find, but the total timespan of any event cluster cannot exceed 72 hours. An edge is also blocked if one article has sentiment above `+0.3` and the other below `-0.3`. Full processing recalculates the supplied history; incremental collection compares new articles only with their 48-hour neighborhood and other newly collected articles. Embeddings exist only in memory and are not persisted.
- Top Drivers uses the highest-`agg_weight` representative for the headline and sentiment. Impact comes from the highest-scoring report in the event, linked separately when different. **Score breakdown** shows the risk, absolute sentiment, uncertainty and relative weight contributions. Three or more distinct publishers in the window give a 1.15× boost to display ranking only.
- Market Overview supports **Last 48 Hours** (default) and **Last 30 Days**. If the 48-hour mode contains fewer than `DRIVER_MIN_EVENTS = 5` events, it expands to 72 and then 168 hours, and the heading shows the actual window. The 30-day mode matches `WORKING_SET_DAYS` and does not expand. The daily market brief continues to use its existing 24-hour payload, so the two windows intentionally differ.
- Unmapped macro and market events are guaranteed inclusion in Top Drivers but retain descending `driver_score` order. Entries included only through this guarantee are marked as a macro fallback and are not pinned to the top.
- Event collapsing does not modify `dedup_factor`, `agg_weight`, or six-dimensional aggregation. Independent reports still contribute separately to Attention and sentiment. Whether cluster members should be down-weighted remains an evaluation question.

Manually recalculate event IDs in a processed CSV:

```bash
python -m src.event_clustering --input data/real_processed_articles.csv --engine embedding
python -m src.event_clustering --input data/real_processed_articles.csv --engine lexical --dry-run
```

## 13. Model Evaluation Toolchain

Generate a 300-item blind-labeling sample from the complete accumulated raw-news set:

```bash
python scripts/sample_for_annotation.py
```

The script and **Step 1** on the Evaluation page use deterministic round-robin balancing across predicted sector x FinBERT class. Sample size and random seed are configurable on the page and default to `300` and `5720`. The same article pool, size, and seed reproduce the exact same `article_id` set; changing the seed generates a new batch. Small strata are exhausted first, and remaining capacity is allocated across strata that still have candidates.

Outputs:

- `data/annotation/annotation_blind.csv`: contains only source article text, URL, timestamp, and blank human-label fields. Prediction fields are strictly prohibited.
- `data/annotation/annotation_manual_raw.csv`: audit copy of the annotator's original input, preserving pre-normalization sector names and evidence-sentence text.
- `data/annotation/annotation_key.csv`: private reconciliation file containing FinBERT probabilities, confidence, predicted sector, risk categories, and evidence sentence. It must not be shown to the primary annotator during the first pass.
- `data/annotation/annotation_meta.json`: final batch size, random seed, generation time, and article-ID fingerprint. Evaluation reports must cite the persisted final-batch seed rather than the page input's current default.
- `data/annotation/sentiment_errors.csv`: optional offline export. Interactive evaluation and uploads do not overwrite this file; use the filtered download on the page.
- `docs/annotation_guide.md`: sentiment boundaries, risk categories, evidence-sentence rules, and the two-pass annotation process.

The two-pass process supports both blind labeling and `sector_ok/evidence_ok`. The primary annotator first labels sentiment and risk and independently selects an evidence sentence without seeing predictions. After those labels are locked, the evaluation owner uses the private key only to reconcile sector and evidence results. `label_evidence_ok` is generated by automatically comparing the annotator and model evidence sentences: a match is recorded when normalized text contains the other sentence or similarity reaches `0.85`.

After labels are completed, the Evaluation page calculates sentiment Accuracy, per-class Precision/Recall/F1, Macro F1, and a 3x3 confusion matrix; a three-way comparison among the all-neutral baseline, the existing lexicon fallback, and FinBERT on the same labels; sector-mapping Accuracy; per-class multi-label risk Precision/Recall/F1 and Macro F1; evidence Top-1 agreement; FinBERT reliability bins; and multiclass Brier score. Evidence Top-1 agreement measures whether both sides selected the same sentence and is a stricter conservative lower bound than the annotation guide's broader acceptability criterion. Risk Macro F1 equally weights the 10 configured canonical risk categories, assigning 0 to unsupported categories while displaying support for interpretation. Blank risk fields are treated as missing rather than `none`; the current batch contains 187 valid risk samples.

Article-classification evaluation and six-dimensional weight sensitivity analysis are independent. Formal ablation and significance testing remain future work.

### 13.1 Weight Sensitivity Analysis

`src/sensitivity_analysis.py` reads the full real-news history exclusively from `data/real_processed_articles.csv`. It rejects Demo sources such as `data/processed_articles.csv` and never falls back to them. The module reuses persisted sentiment probabilities, formula components, and the existing `sector_metrics(weights=...)` path to replay sector-day metrics by UTC publication date without rerunning FinBERT.

Starting from `ENHANCED_WEIGHTS`, each component in each dimension is multiplied independently by `{0, 0.5, 0.8, 1.2, 1.5}` and then renormalized within that dimension so its weights sum to 1. Factor `0` is a single-component ablation; the other factors represent local reductions of 20%/50% and increases of 20%/50%.

Each perturbation reports three stability metrics relative to the default Enhanced result: mean daily Spearman correlation across the 11 sector rankings; mean absolute score change across all sector-days on the 0-100 scale; and mean daily Jaccard overlap of the Top-3 sector sets. The default `pairwise_distance` Disagreement formula does not consume the legacy component weights retained for `legacy_std_mix`, so perturbing those legacy weights may correctly produce zero change rather than forcing an artificial result.

Results are persisted to `data/evaluation/sensitivity_analysis.csv`, including generation time, formula version, fixed real-data source, target dimension and component, perturbation factor, default and renormalized weights, and all three stability metrics. Recalculation occurs only when **Run Weight Sensitivity Analysis** is selected on the Evaluation page. Normal page loads display existing results, generation time, and the most sensitive component in each dimension.
