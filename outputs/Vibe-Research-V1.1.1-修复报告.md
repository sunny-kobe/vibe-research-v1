# Vibe-Research V1.1.1 修复报告

运行编号为 `20261130T152031Z-368410c4`。本次修复只修改 V1.1 扩展目录和报告输出，不修改上游研究引擎，也没有创建正式买入通知或执行交易。

## 原问题与修复

| 问题 | 修复 | 验证 |
| --- | --- | --- |
| quote_time 被 period / as_of 覆盖 | 解析独立 `quote_time`，保留原始字符串，转换为市场时区，计算延迟和交易时段 | 专项测试通过，真实 159915 返回 `2026-11-30T16:14:15+08:00` |
| endpoint partial 污染所有字段 | 增加 endpoint_status 与 field_status，价格可 PASS，PB 缺失单独 NOT_AVAILABLE | 专项测试通过，真实数据已验证 |
| 证券类型混为一类 | 增加 ETF、股票、指数、可转债判定 | 专项测试通过 |
| qfq 字段被复制成 raw 字段 | 腾讯分别取 qfq 与 `adjust=""`，技术指标使用 qfq，撮合与涨跌停使用 raw | 专项测试通过，真实 159915 两套日期交集成功 |
| 月度定投、分批建仓共用 XIRR | 增加 monthly_external、six_batches、prefunded 三种现金流模型 | 专项测试通过，真实矩阵包含三种模型和真实 XIRR |
| work 与 outputs 混用 | 每次审计生成 run_id，结果集中写入 `outputs/v1_1/runs/<run_id>`，Dashboard 只读取 latest.json | Dashboard HTTP 200，最新运行指针读回成功 |
| ETF 穿透缺失仍 PASS | 直接风险单独记录，穿透、重叠和多币种缺口将整体状态限制为 PARTIAL | 真实风险报告为 PARTIAL |
| S2–S4 可能使用未收盘日 K | 当前日期未完成日 K 时 S2–S4 返回 UNKNOWN，S1-A / S1-B 分开记录 | 专项测试通过，真实运行全部保留 UNKNOWN |

## 修改文件

- `v1_1/data_quality.py`
- `v1_1/etf_backtest.py`
- `v1_1/portfolio_risk.py`
- `v1_1/s1_s4_shadow.py`
- `v1_1/run_audit.py`
- `v1_1/dashboard.html`
- `v1_1/tests/test_v111.py`

## 真实数据结果

- 12 个数据端点完成真实取数，SEC filings 和 XBRL facts 仍返回成功。
- 腾讯 ETF 行情的实际 `quote_time` 被保留为独立字段。
- A 股 ETF 回测使用 qfq 指标和 raw 撮合价格。现金分红及完整公司行动仍为 NOT_VERIFIED，因此相关结果标记 PARTIAL。
- 参考组合直接风险计算 PASS，ETF 穿透、ETF 重叠和多币种核算缺失，整体 PARTIAL。
- Shadow Mode 未生成通知。S2–S4 未完成日 K 返回 UNKNOWN。

## 测试结果

| 检查 | 结果 |
| --- | --- |
| V1.1.1 专项 unittest | PASS，9 / 9 |
| V1.1.1 Python 编译检查 | PASS |
| 已安装包 Node 测试 | PASS，351 / 351 |
| 已安装包类型检查 | PASS |
| 已安装包前端构建 | PASS，有 Vite chunk size warning |
| 原版 Python backtest / calc 测试 | NOT VERIFIED，免安装包缺少 pytest，未伪造 PASS |
| 源码 checkout Node 测试 | NOT VERIFIED，源码目录没有 node_modules。已使用实际安装包完成同等 Node 验证 |

## 最新报告路径

- `outputs/v1_1/latest.json`
- `outputs/v1_1/runs/20261130T152031Z-368410c4/summary.json`
- `outputs/v1_1/runs/20261130T152031Z-368410c4/data-quality.json`
- `outputs/v1_1/runs/20261130T152031Z-368410c4/backtests/matrix.json`
- `outputs/v1_1/runs/20261130T152031Z-368410c4/shadow/shadow-report.json`
- `outputs/v1_1/runs/20261130T152031Z-368410c4/risk/reference-risk.json`

Dashboard 地址仍为 `http://127.0.0.1:5931/v1_1/dashboard.html`，当前页面只读最新运行目录。
