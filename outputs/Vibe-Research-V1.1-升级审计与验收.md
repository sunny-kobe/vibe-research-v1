# Vibe-Research V1.1 升级审计与验收

生成时间为 2026-11-30。安装包仍为 Vibe-Research v2.2.8，Git commit 为 `bc2923981ea675d8310e59f2f0f07f1973fac7e9`。本次扩展放在工作区的 `v1_1/`，没有修改上游 `Vibe-Research/` 仓库业务代码，也没有创建交易连接或通知任务。

## 1. 初版审计结论

| 领域 | 结果 | 证据 |
| --- | --- | --- |
| 安装与运行 | PASS | `127.0.0.1:5930` 前端和 `127.0.0.1:8765` API 均监听，API `/health` 返回 `{"ok":true,"version":"2.2.8"}` |
| Node 类型检查 | PASS | `work/typecheck.log`，退出码 0 |
| 前端构建 | PASS | `work/build.log`，Vite 构建完成 |
| Node 产品测试 | PASS | `work/npm-test.log`，351 tests，0 fail |
| Python 回测测试 | FAIL | 免安装包没有 pytest，原版测试导入阶段失败，未删除测试 |
| 原版六阶段研究 | PASS / PARTIAL | 研究引擎、validator、evidence、report 和 SEC 联系方式已存在，前次 NVDA 研究因风险和公告缺口未完成 |
| 原版 A 股 ETF 回测入口 | FAIL | `backtest.gate.assert_a_share_stock` 明确拒绝 ETF / 指数 / 可转债 |
| 原版组合风险体检 | PASS | `backtest.portfolio_xray` 和 `backtest.risk_xray` 已存在，缺数据会进入 gaps |
| 原版研究档案和交易流水 | PASS | 研究库、notes、ledger、holdings replay 和 report archive 均已有实现 |
| 原版 S1–S4 V3.2 机器可读快照 | NOT VERIFIED | 审计未找到可直接读取正式判断结果的端点或持久化快照 |

## 2. V1.1 架构

```mermaid
flowchart LR
  A[原版 registry endpoints] --> B[v1_1/data_quality.py]
  B --> C[统一质量对象]
  B --> D[ETF 日线适配器]
  D --> E[原版 ChinaAEngine / GlobalEquityEngine]
  E --> F[ETF 回测矩阵]
  B --> G[S1-S4 Shadow Mode]
  B --> H[VOO QQQM NVDA GOOGL 价格面板]
  H --> I[原版 risk_xray]
  I --> J[参考组合风险报告]
  F --> K[JSON / Markdown 证据]
  G --> K
  J --> K
  L[原版研究档案 / ledger] --> K
```

质量对象包含 `symbol`、`market`、`instrument_type`、`field`、`value`、`currency`、`unit`、`source`、`quote_time`、`fetched_at`、`timezone`、`market_session`、`frequency`、`adjustment`、`freshness`、`validation_status` 和 `raw_data_reference`。

## 3. 新增文件

| 文件 | 作用 | 状态 |
| --- | --- | --- |
| [v1_1/data_quality.py](../v1_1/data_quality.py) | 调用原版取数器，统一质量对象、时间和数值校验 | PASS |
| [v1_1/etf_backtest.py](../v1_1/etf_backtest.py) | A 股 ETF 适配、VOO / QQQM 适配，复用原版引擎和交易规则 | PASS |
| [v1_1/s1_s4_shadow.py](../v1_1/s1_s4_shadow.py) | V3.2 S1–S4 只读 Shadow Mode | PARTIAL |
| [v1_1/portfolio_risk.py](../v1_1/portfolio_risk.py) | 参考组合风险计算，复用原版 risk_xray | PASS |
| [v1_1/decision_record.py](../v1_1/decision_record.py) | 可追溯投资决策记录结构和分类校验 | PASS |
| [v1_1/run_audit.py](../v1_1/run_audit.py) | 一键生成质量、回测、Shadow 和风险报告 | PASS |

## 4. 数据源实测

最新质量报告在 [data-quality.json](v1_1/data-quality.json)。

| 数据范围 | 实测结果 | 数据边界 |
| --- | --- | --- |
| 159915、159819、512480、563360、515880、601899 实时行情 | 腾讯端点返回，前五只部分状态，601899 完整 | 腾讯行情中的 ETF PE / PB 零值按缺失处理 |
| 159915、159819、512480、563360、515880 日 K | 腾讯前复权日线真实返回，约 518–641 根 | 无成交额，A 股涨跌停使用复权前收近似 |
| VOO、QQQM、NVDA、GOOGL 报价 | 港美股报价端点真实返回 | VOO 和 QQQM 部分字段缺失，NVDA 和 GOOGL 完整 |
| VOO、QQQM 5 年日 K | Yahoo 真实返回约 1255 根 | OHLC 不含现金分红总回报 |
| NVDA SEC filings | SEC 官方端点返回 21 条证据 | 使用本机保存的 SEC 联系方式，未进入报告内容 |
| NVDA SEC XBRL facts | SEC 官方端点返回 80 条证据 | 公司事实数据，不等于完整估值模型 |
| ETF 成分权重 | 没有可用的 VOO / QQQM 历史持仓端点 | NOT VERIFIED |
| ETF 历史估值 | 没有 ETF 历史 PE / PB 分位端点 | NOT VERIFIED |

## 5. ETF 回测验收

完整矩阵在 [matrix.json](v1_1/backtests-matrix.json)。

本次跑了 7 个标的、6 个策略，共 42 项。买入持有、每月定投、六批分批投入和 MA200 产生真实成交与原版指标。估值分位和估值加趋势策略均标为 NOT VERIFIED，没有用价格分位冒充估值分位。

| 策略 | 结果 | 交易规则 |
| --- | --- | --- |
| 买入持有 | PASS | 原版引擎，A 股 T+1、整手、费用、涨跌停逻辑保留 |
| 每月定投 | PASS | 现金预置模型，rebalance 执行，记录交易费用和 XIRR 近似值 |
| 六批分批投入 | PASS | 六个等份目标仓位，rebalance 执行 |
| MA200 趋势过滤 | PASS | 200 日滚动均线，信号后移一根成交 |
| 历史估值分位择时 | NOT VERIFIED | 缺少真实 ETF 历史估值序列 |
| 估值与趋势联合 | NOT VERIFIED | 缺少真实 ETF 历史估值序列 |

当前结果可以计算 CAGR、XIRR 近似值、最大回撤、夏普、年化波动、月度和年度收益、交易次数、费用、滑点影响所需的原版指标。现金分红、分红再投资、现金收益、历史 ETF 成分变化和严格的样本外窗口仍未接入，不能把当前结果称为含分红总回报或完整稳健性结论。

## 6. S1–S4 Shadow Mode

结果在 [shadow-report.json](v1_1/shadow-report.json)。监控对象是 563360、159915、512480、159819、515880 和 601899。

S2、S3、S4 使用已完成日 K 计算。S1 尝试分钟级结构，当前分钟端点没有返回可用序列，且市场广度、行业量价和核心权重承接没有统一端点，所以 S1 保留 UNKNOWN。S4 即使价格条件满足，也保留盈利和估值反证缺口。所有结果都是 `suppressed_shadow_mode`，没有通知、没有自动交易。

正式 V3.2 与扩展规则的逐次差异暂时无法计算，因为原版没有可机器读取的正式判断快照。报告没有把 UNKNOWN 当成不满足，也没有伪造差异。

## 7. 参考组合风险

风险报告在 [reference-risk.json](v1_1/reference-risk.json)。它使用计划参考权重 VOO 35%、QQQM 35%、NVDA 15%、GOOGL 15%，不是用户实际持仓。

四个价格序列有 1255 个共同交易日。直接持仓 HHI 为 0.29，有效持仓数约 3.45，前三项直接权重为 85%。风险贡献中 QQQM、NVDA 和 VOO 占比较高。由于缺少 ETF 成分披露，NVDA 和 GOOGL 在 VOO、QQQM 内的真实穿透权重没有叠加，ETF 重叠分析为 NOT VERIFIED。

## 8. 验收与限制

| 项目 | 状态 | 说明 |
| --- | --- | --- |
| 原版前端类型检查 | PASS | 退出码 0 |
| 原版前端构建 | PASS | Vite 构建完成 |
| 原版 Node 测试 | PASS | 351 / 351 |
| 原版 Python 回测测试 | FAIL | 缺 pytest，未安装新依赖，未删除测试 |
| 数据质量中心 | PASS | 12 个端点实测，含 SEC 官方接口 |
| A 股 ETF 回测 | PASS | 4 类真实可运行策略 |
| ETF 估值择时 | NOT VERIFIED | 数据源缺失 |
| S1–S4 监控 | PARTIAL | 已 Shadow，分钟和广度缺口未补齐 |
| 组合直接风险 | PASS | 复用原版 risk_xray |
| ETF 穿透风险 | NOT VERIFIED | 成分权重端点缺失 |
| 投资决策档案 | PASS | 提供结构和事实分类校验，尚未写入具体投资结论 |
| 自动交易 | PASS | 没有连接交易权限或执行交易 |

## 9. 独立判断

V1.1 已经达到可以用于日常投研资料整理、价格和财务证据追溯、A 股 ETF 价格口径回测、参考组合直接风险分析的程度。它还没有达到可以依赖 ETF 历史估值择时、完整穿透 VOO + QQQM、自动触发 S1–S4 正式提醒或生成含分红总回报的程度。

独立只读面板在 `http://127.0.0.1:5931/v1_1/dashboard.html`，由 [v1_1/dashboard.html](../v1_1/dashboard.html) 提供。它不替换 5930 主应用，也不写入原版数据。

值得继续改造的部分是 ETF 成分披露适配、分红和公司行动现金流、严格的样本外回测、正式 V3.2 快照接口，以及把数据质量和 Shadow 结果接入原版页面。当前最简单的长期方案是继续保留 Vibe-Research 作为研究证据和研究档案工作台，把交易流水与组合账本继续交给原版，暂时不要把缺失数据用 AI 推断补齐。
