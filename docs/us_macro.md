# 美国非农、CPI、PPI：免费核验与漏报处理

## 怎么看

进入「财经舆情监测 → 覆盖核对」。卡片展示统计期，不以采到的当天作为指标月份。「核验依据」列出季调序列、前值、本期值与本机观测时间。首次发布、事后补报和当前序列不是一个概念。

| 证据 | 来源及作用 | 不可推出 |
| --- | --- | --- |
| 快讯 | 发布窗口内，InvestingLive、Investing.com、CNBC、FXStreet 等已配置媒体中明确写出美国指标及数值的合格标题可先报 P2 | 新闻不是官方证明。即使多家转述也不能填平原文缺口 |
| 新闻稿 | 在指定 BLS 订阅内核对当地发布日期、实际采到时间、标题和明确提及的统计月份 | 仅有标题不能证明所有分项已取到 |
| 统计数据 | [BLS Public Data API v1](https://www.bls.gov/developers/api_signature.htm) 与 [圣路易斯联储 FRED](https://fred.stlouisfed.org/) 分开取数，逐项核对相同统计月及相邻月份。无密钥、无付费生成 | 两个通道的原始统计发布方均为 BLS，不代表独立调查、新闻稿已入库或一定是最初发布值 |
| 补位及冲突 | 仅序列有证据且写入预警时为「权威数据补位」。两路季调前值或本期值不一致时标「数值待核」，保留各自版本及时间 | 未见数据不是 0，也不能仅凭数值差异断言哪一方错误 |

## 口径

- 非农就业：[CES0000000001](https://data.bls.gov/timeseries/CES0000000001) 与 [PAYEMS](https://fred.stlouisfed.org/series/PAYEMS)，全国非农就业总量（季调，千人）。相邻月之差乘 1,000 得人数变化，不是总就业人数。失业率另读 LNS14000000，不把 ADP、初请或预测值当作非农。
- CPI：CUSR0000SA0 与 [CPIAUCSL](https://fred.stlouisfed.org/series/CPIAUCSL)，全美城市消费者全部项目季调指数。同比另用 CUUR0000SA0 未季调序列。参见 [BLS CPI 代码说明](https://www.bls.gov/cpi/factsheets/cpi-series-ids.htm)。
- PPI：WPSFD4 与 [PPIFIS](https://fred.stlouisfed.org/series/PPIFIS)，最终需求季调指数，不用全部商品 PPI 或核心 PPI 代替。同比另读 WPUFD4 未季调序列。参见 [BLS 分类表](https://www.bls.gov/ppi/fd-id/ppi-final-demand-intermediate-demand-aggregation-indexes-by-title-and-series-id.htm)。
- 月环比为季调指数本期除以上月、减 1 后乘 100；同比使用未季调本期与去年同月。用十进制定点运算展示一位小数。主值缺当月或前月则不出数；同比、失业率缺项只留空。双路核对针对主指标前后两个季调值，附加项不冒称双路核验。
- 统计期通常为发布月的上一个月，跨年按自然月换算。若官方延期跨月，在 [release_watch.json](../data/release_watch.json) 的对应项目通过 `periods` 对象显式指定“发布日期 → YYYY-MM”。时区使用 America/New_York，夏令时自动切换。日期超出配置不推算下一次发布日期。
- 统计序列不是新闻正文。使用计划发布时点对齐所属事件，标记为推算时间，不计入精确首见延迟；真实采到时点决定回放可见性。新数值保留历史版本，即使回到旧值也留痕。同一统计期两路相同季调数据不重复计数，不交给英文情绪模型。

## 时效和预算

- 发布前 5 分钟进入重点监测；自动值守在发布前 40 秒不再启动慢批次，临近时按时间边界唤醒。发布后快讯与统计通道分开提交，先到的合格证据不等待慢镜像。前 15 分钟快讯与 FRED 目标间隔 60 秒，之后适当放宽。FRED 重点跟踪至发布后约 2 小时，平时每小时检查。
- [BLS 明确提示 API 可能滞后一天](https://www.bls.gov/bls/api_features.htm)；其[未注册额度](https://www.bls.gov/developers/api_faqs.htm)为每日 25 次查询。项目使用一笔请求合并 6 个序列，平时每 6 小时检查；在发布后优先尝试并阶段性复查。按本机数据库滚动 24 小时最多 20 次、间隔至少 60 秒，手动、定时和失败尝试共用预算。不同部署或其他程序的请求不在此计数。
- 已知拒绝访问和限流仍遵守退避。新闻稿订阅故障不会阻止统计通道，接口 HTTP 200 却返回上月值也不会被记成本期。交易日近似时窗（纽约工作日 09:20–16:10，不含特殊休市校正）内股票模板目标间隔缩短至 5 分钟；短列表会依据实测覆盖时长缩短间隔。
- 日程新增 [美国 BEA 发布计划](https://www.bea.gov/news/schedule)和[次年日程](https://www.bea.gov/news/schedule/next-year)中的 GDP、个人收入与支出（含 PCE）、货物与服务贸易、国际收支等 42 个节点。它们独立按 BEA 原件检查，不套用 BLS 序列补位。登记者需跟进官方改期。
- 本机「采集质量」分开展示按发布时间统计、按近一小时首次采到时间统计的延迟，以及慢源分布。目标检查频率、接口往返耗时、消息首见延迟和发布到预警耗时不能互换。

## 复验

```bash
python -m src.monitor_scan --macro
python -m src.release_watch
python -m src.release_watch --require-original
python -m unittest discover -s tests -p test_macro_data.py -v
```

第一条只请求统计通道。第二条在缺少权威证据、已收未预警或数值冲突时退出 1；第三条还会把只有统计序列、缺原文的项目判为不完整。自动值守仍由本地看板侧栏或 `持续采集.cmd` 开启。

### 2026-12-18 本机开发验证

三项 2026 年 11 月数据在北京时间 23:44 用 BLS API 和 FRED 补录，两个通道各 3 项，按统计期合并为 3 条迟到补报。23:55 再查均返回 HTTP 200，新增 0，未进入模型待处理队列。对照公开新闻稿：

| 项目 | 实际序列：上月 → 本月 | 计算结果 | 对照原文 |
| --- | --- | --- | --- |
| 非农就业 | 159,215 → 159,209 千人 | −6,000 人，失业率 4.0% | [12 月 4 日非农](https://www.bls.gov/news.release/archives/empsit_12042026.htm) |
| CPI-U | 337.476 → 337.196 | 环比 −0.1%，同比 +3.7% | [12 月 10 日 CPI](https://www.bls.gov/news.release/archives/cpi_12102026.htm) |
| 最终需求 PPI | 159.931 → 159.731 | 环比 −0.1%，同比 +5.7% | [12 月 15 日 PPI](https://www.bls.gov/news.release/archives/ppi_12152026.htm) |

这三次是历史补报，并非在实际发布瞬间取得。数值对照由公开新闻稿核实，不将人工核对记作系统抓到的原件。当时普通核对退出 0、严格原文核对退出 1；不对原始 403 通道虚报恢复。不以这三条记录宣称全市场无漏报。
