# Vibe Research V1.2 个人扩展

基于 [Vibe Research](https://github.com/simonlin1212/Vibe-Research) 的本地投研与监控扩展。V1.2 默认运行 Shadow Mode。策略、回测、通知及其已验收范围见 [V1.2 验收报告](outputs/Vibe-Research-V1.2-验收.md)。

总纲审计、模块缺口和当前迭代见 [产品路线图](ROADMAP.md)。

## 安装

监控、Dashboard 和 MCP 使用 Python 3.12，并通过项目锁定依赖安装 PDF 读取等组件。已有上游目录可直接复用。

```sh
./scripts/bootstrap
# bootstrap also installs the Chromium browser used by the real Dashboard tests.

# 已有上游 checkout 时，将该路径指向现有目录。
git clone https://github.com/simonlin1212/Vibe-Research.git Vibe-Research
git -C Vibe-Research checkout bc2923981ea675d8310e59f2f0f07f1973fac7e9
export VIBE_RESEARCH_HOME="$PWD/Vibe-Research"
export VIBE_RESEARCH_PYTHON="$PWD/.venv/bin/python"
```

运行完整上游研究或使用包含 BaoStock、AKShare 的审计端点时，将上游取数依赖安装到独立环境。

```sh
python3.12 -m venv work/upstream-python
work/upstream-python/bin/python -m pip install -r "$VIBE_RESEARCH_HOME/.agents/skills/data-access/scripts/requirements.txt"
```

启动上游 API 时将 `VRA_PYTHON` 指向该环境的 Python 绝对路径。运行个人审计时用 `VIBE_RESEARCH_PYTHON` 指定同一解释器。个人审计按上游注册表决定调用脚本，交易日历和历史 PE 使用各自的独立脚本。

## 启停与核验

从仓库根目录运行。`./scripts/vibe` 优先使用 `VIBE_RESEARCH_PYTHON`，其次使用项目 `.venv`、`python3.12` 或 `python3`，因此不依赖系统 `python` 别名或固定安装路径。首次使用可以执行 `probe`，交易时段走实时核验，收盘后取得报价并确认当日日 K。

```sh
./scripts/vibe monitor probe
mkdir -p work/v1_2
./scripts/vibe start
./scripts/vibe health
tail -f work/v1_2/monitor.log
```

停止时运行 `./scripts/vibe stop`。脚本会核对 PID 对应命令属于本项目后再发送 SIGTERM，SQLite 进程锁仍避免重复监控。健康检查返回当前心跳年龄、市场状态和最后有效行情时间。数据及日志位于本地 `work/v1_2/`。

需要前台进程监察时运行 `./scripts/vibe supervise`。监控子进程退出会触发重启。每次启动后先等待启动宽限和心跳阈值两者中的较长时间，再检查 SQLite 心跳。缺失、不可读或过期的心跳会触发重启。日历待核验和行情降级时，只要心跳有效，监控就继续运行。一次 Supervisor 运行默认最多重启 3 次。收到 SIGTERM 后会先停止子进程。可以用 `--max-runtime-seconds` 做有界恢复演练。

需要登录后自动运行时，可以生成用户级服务配置。生成命令只输出文件，不安装或启用系统服务。

```sh
./scripts/vibe launchd-plist > /tmp/com.sunny-kobe.vibe-research-monitor.plist
./scripts/vibe systemd-unit > /tmp/vibe-research-monitor.service
```

macOS 创建 `work/v1_2` 日志目录，将 plist 复制到 `~/Library/LaunchAgents/` 后，用 `launchctl bootstrap gui/$(id -u) <plist>` 加载。Linux 将 service 文件复制到 `~/.config/systemd/user/` 后，用 `systemctl --user daemon-reload` 和 `systemctl --user enable --now vibe-research-monitor.service` 加载。通过 `journalctl --user -u vibe-research-monitor.service` 查看日志，用 `systemctl --user status vibe-research-monitor.service` 核对状态。服务模板默认 `VIBE_NOTIFY_CHANNEL=off`，正式通知仍需单独启用。

盘中每轮重新获取报价，并在策略评估前复查新鲜度。已验证的完整 5 分钟窗口只可在同一标的、同一截止时间复用，复用记录标为 `REUSED`，策略证据的 `bar_round_id` 指向首次取到该窗口的运行。切换到新的截止点或进程重启后重新取数。新窗口取数失败时，策略保持 UNKNOWN。

面板分别显示报价、分钟线和策略证据。数据源失败但备用数据通过同样校验时，行情仍可用。策略专有证据不足时，策略保持部分就绪。收盘集合竞价使用单独的时段状态。

Worker 会在每轮开始和完成时重新计算交易时段。若报价或分钟线请求跨越午休、收盘集合竞价或交易日，原始请求审计仍保留，跨时段结果不会进入当前窗口或产生数据告警，下一轮按新时段重新取数。`phase_transition` 只在单次请求实际跨越边界时写入报告。报价质量同时记录供应商报价年龄和本机接收时的供应商延迟，供应商时间晚于接收时间时拒绝该报价。

收盘确认后的 `daily_trend` 报告显示 S2／S3／S4 诊断和日 K 日期，盘中可查看最近保存的一次。短、中、长阶段分别使用 25、60、70 个连续交易日，上一交易日未验证或序列缺口会保留 UNKNOWN。S2 使用 MA20 与近五日低点，S3 加入 MA60 和高低点结构。两者都要求已确认的对照标的日线显示最近五日参与度改善。这里用未复权日线做 Shadow 候选诊断，除权与放行证据仍需另核。S4 只展示已知价格条件，盈利、估值和组合风险审核缺失时保留 UNKNOWN。

收盘运行会把当日完整日 K 和对照标的历史一起写入本地报告。日 K 确认通过只代表收盘数据和价格结构诊断完成，资金、基本面和港股特殊证据仍分别保留待核验状态。

520500 的港股证据必须同时提供带时区 `as_of` 和 `source_ref` 的 HSIDI 指数、成分参与度、ETF IOPV、HKD/CNY 汇率和 ETF 价格。参与度需要说明上涨、下跌和总成分数量及改善状态。程序根据 ETF 报价和 IOPV 计算折溢价，并按 `hk_max_premium_pct` 校验。证据缺失、过期、时段不同步或折溢价超限时，策略保持 `UNKNOWN`。

```sh
./scripts/vibe audit
./scripts/vibe dashboard
# 随后浏览 http://127.0.0.1:5932/
./scripts/vibe replay --start 2026-11-30 --end 2026-12-01 --hk-breadth
```

`--hk-breadth` 用腾讯历史分钟快照重建恒生创新药指数的参与度。对每个共同开市的 5 分钟时点，使用前一整分钟的价格和前一港股交易日的官方成分及收盘价。每段开市首个样本只计涨跌分布，之后比较相邻时点的上涨成分数。缺少任一成分快照或昨收核验失败时，该时点显示 `UNKNOWN`。原始响应和报告存放于 `--out`，腾讯接口只返回近期交易日。真实盘口、历史 IOPV 和资金审核仍需独立证据。

Dashboard 仅监听本机回环地址并提供指定报告。Worker 自行运行，健康检查可通过 `python -m v1_2.monitor health` 从 SQLite 只读取得。健康检查返回 `PASS`、`DEGRADED`、`STALE` 或 `UNKNOWN`，其中 `STALE` 表示最近心跳超过配置的 180 秒阈值，`UNKNOWN` 也覆盖交易日历未核验。自动监察可加 `--strict`，此时只有 `PASS` 返回零退出码。A 股日历已核验至 2026 年末，港股日历已核验至 2027 年末。Worker 在当前已核验日历只剩 31 天时提示续期。

Dashboard 同时提供仅绑定回环地址的只读查询接口。`GET /api/monitor/status` 返回心跳、行情、策略和运行版本，`GET /api/monitor/signals` 返回各标的的状态摘要，`GET /api/monitor/alerts` 返回本地投递尝试记录，`GET /api/monitor/reviews` 返回决策复查摘要，`GET /api/reference-risk` 返回公开参考组合风险摘要。风险接口只读取已发布的参考风险报告。接口不提供账户写入、交易或通知发送能力，也不读取公开仓库中的私人账户文件。

Dashboard 的「信号历史」读取 `GET /api/monitor/events`，显示最近 10 条触发与失效时间、失效原因和对应投递状态。该接口由同源 Dashboard 携带 `X-Vibe-Local-View: monitor-events` 调用。事件引用包括记录 ID、运行 ID、确认 K 线时点与规则版本。响应限于事件元数据。

本地 MCP 查询服务使用 stdio JSON-RPC，启动命令为 `./scripts/vibe mcp`。可将仓库内 `scripts/vibe` 的绝对路径设为 MCP command，参数为 `["mcp"]`。先按安装步骤同步锁定依赖。

- `get_market_overview` 查询六个公开指数快照，保留报价时间、来源及新鲜度。 `get_etf_comparison` 读取三只核心 ETF 已核对的公开收益、费率、跟踪误差和证据引用。
- `get_backtest_result` 按 `symbol` 查询已发布的 ETF 审计回测。可传 `strategy` 缩小范围，也可传 `run_id` 读回指定历史版本。默认读取最近发布的审计，返回指标、限制、引擎版本和归档指纹。策略缺少证据时保留原有状态和空指标。
- `get_monitor_status`、`get_signal`、`get_alert_history`、`get_decision_reviews`、`get_reference_risk` 和 `get_signal_history` 查询监控与研究摘要。`get_signal_history` 支持按 `symbol` 筛选并指定 `limit`（1 至 50）。

### 市场概况

打开本地 Dashboard 会请求一次公开市场快照，点击「刷新行情」可重新获取。首页显示沪深 300、创业板指、恒生指数、恒生科技指数、标普 500 和纳斯达克综合指数的点位、较昨收涨跌幅与供应商时间。API 为 `GET /api/market/overview`，返回获取时间、来源和原始响应指纹。

当前采用腾讯单一批量行情。以获取时刻为参照，供应商时间在 15 分钟内显示「近期快照」，更早的记录保留原时间，超过 7 天只留过期状态。抓取失败和单行校验失败会分别显式标注。美股交易日历状态保留待验证。手机可横向滚动查看时间和状态。

### 个人资产总览

首页默认显示尚未配置账户快照。需要在本机查看时，使用历史收益清单中已确认、带文件指纹的单个估值点。启动 Dashboard 时显式指定该文件。

```sh
VIBE_DASHBOARD_ACCOUNT_CHECKPOINT=.local/history/point.json ./scripts/vibe dashboard
```

首页以该对账时点为准显示人民币总资产、现金占比、分账户现金和证券估值，以及按计价币种汇总的估值占比。快照或持仓指纹不一致时隐藏金额。

同时提供收益清单时，首页用已经确认的现金流水计算累计投资盈亏和收益率。

```sh
VIBE_DASHBOARD_ACCOUNT_CHECKPOINT=.local/history/point.json \
VIBE_DASHBOARD_PERFORMANCE_MANIFEST=.local/history/manifest.json ./scripts/vibe dashboard
```

收益历史末点的时间、金额和对账文件指纹须与首页快照一致。今日收益计算从北京时间零点到同日对账时点的人民币投资盈亏，扣除期间外部净入金。没有零点估值时，保留累计收益并提示待核对日初估值。估值点之间存在外部资金流时，将累计收益率标为近似值。

账户摘要由本机回环 HTTP 服务提供，页面以同源请求读取，响应禁用缓存。配置开启后，本机能够访问该端口的程序可发出符合要求的请求。仅在自己的本地会话开启该视图，账户资料保存在忽略目录。

展开「持仓风险」可查看标的集中度、主要发行人的直接与间接权重、行业、投资归属国和披露覆盖情况。首页沿用账户对账时点和同一份资产净值作为分母。基金披露按当时已发布且持仓期末距估值日不超过 120 天的资料计算。各基金的披露日期、披露链接、未归属权重和已披露重叠下限均保留。

内置的已核验 A 股季报可直接使用。要加载 VOO、QQQM 的本地 SEC 申报，在启动命令一并指定 `VIBE_DASHBOARD_FUND_DISCLOSURES=.local/fund-filings`，每只基金使用以代码命名的 `.txt` 申报文件。文件格式和来源见下文「ETF 穿透与组合重叠」。

如需在同一卡片查看限额与压力情景，启动时一并指定 `VIBE_DASHBOARD_RISK_POLICY=.local/risk-policy.json`。它沿用下文「组合风险预算与压力情景」的配置。回撤限额只采用与账户末点完全一致的精确时间加权收益历史。股票和行业冲击显示净值变化区间，汇率情景按账本的计价币种折算。

### 机会与观察池

可用 BaoStock 的历史市盈率生成沪深普通股观察线索。命令使用最近完整交易日的正 PE TTM，与该公司此前的正 PE TTM 样本比较。样本至少为 252 个有效交易日，排除当日、停牌日和非正值。百分位计算统计低于或等于当前 PE 的样本占比。

```sh
VIBE_RESEARCH_PYTHON="$PWD/work/upstream-python/bin/python" \
  ./scripts/vibe v1_2.opportunity_screen .local/valuation-watch.json 601899 600519 \
  --max-percentile 20 --evidence-root work/valuation-watch
VIBE_DASHBOARD_OPPORTUNITIES=.local/valuation-watch.json ./scripts/vibe dashboard
```

请按实际研究范围指定标的和阈值。示例中的 20 指 20% 分位。输出新观察池，保留日期、有效样本数和原始数据指纹。缺数据的标的保留「数据不足」，观察池记录附带后续财报核验任务。

可为已完成研究的标的增加 `--financial-snapshot .local/research/<指纹>.json`。多只标的可重复传入该参数，每只标的对应一份归档。筛选结果追加同一来源、同报告期累计口径的营收、归母和扣非同比及扣非净利率变化。同期基数非正时保留状态，缺失或不匹配的财务证据显示待核验。来源保留归档指纹和证据编号。

同时指定 `--issuer-report .local/issuer/601899.json`，可核对人工从两期季报摘录的营收、归母和扣非，并显示同期经营现金流净额。清单和两份原始 PDF 放在同一私有目录。程序核对 PDF 指纹、来源、报告期、发布日期及与研究归档一致的金额。观察池保留原报出处、PDF 页码和指纹。601899 的来源地址、文件名和摘录见 [季报样例](v1_2/examples/601899-issuer-q3-financials.json)。

如两期均有可核对的资本开支摘录，在各期填写 `capital_expenditure_cum`（人民币元）和 `capital_expenditure_page`（从 1 开始的 PDF 页码）。只取合并现金流量表中购建固定资产、无形资产和其他长期资产支付的现金。页面展示两期支出、经营现金流净额减该项支出的差额与同比，先用原始金额计算再舍入。该差额用于筛查现金流变化，持续性、维持性资本开支和并购现金流需另查。旧清单可以继续只提供经营现金流。如果已有资本开支字段但两期资料不齐，页面显示待核验。

用现有上游工作台的自选生成本地观察池。导入保留标的、创建时间、备注和原记录编号。每条导入项起始分类为数据不足，优先级为 3。命令只在指定文件尚未存在时生成观察池。

```sh
./scripts/vibe v1_2.opportunities .local/opportunities.json --import-watch /path/to/upstream/api.token
./scripts/vibe v1_2.opportunities .local/opportunities.json
VIBE_DASHBOARD_OPPORTUNITIES=.local/opportunities.json ./scripts/vibe dashboard
```

在本地文件编辑每条记录。优先级 1 最高，分类可用 `RESEARCH`、`WATCH`、`VALUATION_NOT_MET`、`RISK_TOO_HIGH`、`INSUFFICIENT_DATA` 或 `EXCLUDED`。除「数据不足」外，记录需要填写发现依据 `basis`、当前假设 `thesis`、反证 `counterevidence`、研究任务 `next_task`、进入观察条件 `entry_condition`、退出条件 `exit_condition` 和来源 `source_refs`。首页按优先级排序，支持分类筛选和展开详情。手动新增时填写代码 `symbol` 和带时区的发现时间 `discovered_at`。

已有归档研究可在本地记录中填写 `research_sha256`，值为归档文件名中的 64 位指纹。验证观察池时可用 `--research-archive .local/research`。在首页查看时，启动命令同时设置 `VIBE_DASHBOARD_RESEARCH_ARCHIVE=.local/research`。详情显示研究完成状态、证据数量、归档时间和指纹。研究正文沿用 `research_snapshot inspect` 核验后的本地归档。

对标为 `RESEARCH` 且资料齐全的条目，可预览和提交上游研究任务。

```sh
./scripts/vibe v1_2.opportunity_research preview .local/opportunities.json 159915
./scripts/vibe v1_2.opportunity_research submit .local/opportunities.json 159915 --token-file /path/to/upstream/api.token
./scripts/vibe v1_2.opportunity_research status .local/opportunities.json 159915 --token-file /path/to/upstream/api.token
```

相同研究内容、模式和版本使用同一个运行编号。已接受后重复提交只回读状态。需要主动重跑时，将相同的 `--revision` 新值用于预览、提交和查询。默认是无模型取证模式，上游终态可能为失败并保留已取得的证据。需要完整研究时，提交和查询均加 `--with-agent`，由已配置的本机上游来源负责生成报告。上游原生研究接收标的和运行设置，机会条目的假设、反证和任务说明留在本地观察池。

报告通过上游最终校验后，可以用同一条目和运行参数归档。

```sh
./scripts/vibe v1_2.opportunity_research archive .local/opportunities.json 159915 \
  --with-agent --token-file /path/to/upstream/api.token --archive .local/research
```

归档核对运行编号与标的，读取通过校验的报告和证据。将返回的 `research_sha256` 填入原观察项，可在下次打开首页时核对归档覆盖。

### 回测的交易日参考价

有 Shadow 监控原始行情的交易日，可从私有 SQLite 导出已接受的腾讯报价观察，再用相同日期的未复权日线复核。示例命令使用已有的收盘日证据。

```sh
python -m v1_2.reference_prices work/v1_2/monitor.sqlite3 sz159915 2026-12-01 --archive .local/execution-references
VIBE_EXECUTION_REFERENCES=.local/execution-references python -m v1_1.etf_backtest 159915
```

回测只会应用同标的、同交易日且报价、涨跌停范围一致的档案。收盘观察还须与原始日 K 收盘价一致。指标报告保留已核对参考价的覆盖行数。缺档案的日期继续阻止 A 股撮合，除权除息现金账另行核验。盘中的当日日线未完成时，归档的参考价不会把它变成已收盘日线。

每个回测日同时记录证券市值、组合总值和 `capital_exposure`。报告汇总 `max_capital_exposure` 与观察日平均暴露，均来自同一现金流账本。预存资金模型的闲置现金会降低早期暴露比例，不能被投入金额替代。

回测引擎 `V1.2-ledger-6` 从同一单位净值计算 CAGR、夏普比率和 Sortino 比率。CAGR 按首次入金至最后估值的自然日数年化。夏普与 Sortino 使用 0% 参考门槛，按 252 个交易时段年化。Sortino 的下行偏差以全部观测为分母。首个交易日从初始单位净值 1 算到收盘，纳入当日成交成本。样本不足或相应分母为零时，比率为空。报告同时记录实际模拟成交笔数和收盘持有份额的交易日数。

可选的成本敏感性会对同一价格序列和同一外部现金流日程分别重跑完整账本。情景文件是本地 JSON 数组，可调整佣金、最低佣金、卖出税和滑点档位。

```json
[
  {"label": "base"},
  {"label": "stress", "commission_multiplier": 2, "slippage_ticks": 2}
]
```

```sh
export VIBE_COST_SENSITIVITY=.local/backtest-cost-scenarios.json
./scripts/vibe v1_1.etf_backtest 159915
```

结果中的 `cost_sensitivity` 保存情景文件指纹、实际费率、费用、最终资产、总收益、时间加权收益、XIRR、回撤和暴露。空仓期间仍记录现金。零佣金乘以任何倍数仍为零。固定滑点按买入加价、卖出减价计算，A 股同时校验开盘和估算成交价的涨跌停条件。时间加权收益在入金前用当日开盘价给原持仓估值。回撤采样自每日收盘单位净值。

使用固定日期分段，对照同一 ETF 的 MA200 和买入持有。

```sh
./scripts/vibe v1_1.etf_backtest VOO --start 2024-01-02 \
  --holdout-start 2025-01-01 --end 2026-11-30 --cash 100000 \
  --output work/voo-holdout
```

两个窗口各自重新注资，使用相同起始资金和日期。MA200 只用前一收盘及更早的 K 线，允许窗口开始前预热。完整成交和现金账本分别保存到窗口目录，`holdout.json` 汇总比较。日期由研究者指定，示例属于回溯性分段。美股默认采用美元价格口径，可通过下节的档案纳入现金分派。

`holdout.json` 的 `buy_hold_comparison` 列出 MA200 相对买入持有的期末资产、TWR、最大回撤、平均资本暴露和年化波动率差值。核对标的、市场、资金日程、执行窗口行情指纹、分派档案、模拟日期与基础费用规则后才给出差值。撮合未核验或输入不一致时，报告保留原账本并标明无法比较的原因。

滚动样本外实验可在每个训练窗口重新选择均线周期。训练按扣除基准成本后的时间加权收益排名，分数相同时选更短的周期。候选均须通过训练预热和撮合校验。每轮使用接下来的完整测试窗口，对照固定 MA200 和买入持有。

```sh
./scripts/vibe v1_1.etf_backtest QQQM --walk-forward --start 2024-01-02 --end 2026-11-30 \
  --train-bars 252 --test-bars 126 --ma-days 20 60 120 200 --output work/qqqm-walk-forward
```

`walk-forward.json` 汇总参数、训练和测试区间、指标及明细账本位置。已有成本情景会按选定参数重跑测试期。各窗口从现金重新开始，盈亏按窗口查看。报告保留不足一个完整测试窗口的尾部观测数。

报告也提供按训练期暴露配置的被动基准。基准在测试首日用选定策略的训练期日均资本暴露作为 ETF 买入预算比例，其余资金留作现金，持有至窗口结束。所有对照共享入金、分派档案和撮合逻辑。报告列出测试期实际日均暴露、年化波动率和 TWR 的差值。波动率取账本单位净值的每日收益样本标准差乘以 √252。实际风险可比性与前瞻验证继续待验。

滚动测试的 `benchmark_comparisons` 使用同一校验，分别给出选参策略相对买入持有、固定 MA200 和按训练期暴露配置基准的差值。统一差值的方向为策略减去基准。最大回撤以负值记录，差值为正表示策略回撤较浅。

### 回测的现金分派

境内 ETF 和美国 ETF 回测可读取现金分派档案。将证据文件命名为 `证券代码.json`，设置 `VIBE_CASH_DISTRIBUTIONS` 指向该本地目录。每条记录含登记日、除息日、发放日、每份现金额和来源。境内 ETF 使用 `CNY` 并提供公告日期。美国普通现金分派使用 `USD`，披露来源未给出公告日时可留空。档案格式见 [560610 分派样例](v1_2/examples/560610-cash-distributions.json)。

境内 ETF 按登记日收盘份额确认权利。美国普通现金分派按除息日开盘撮合前的模拟持仓确认权利。除息时挂应收，到账时按发放日收盘转入现金，发放日缺交易时在下一根 K 线收盘记入。应收与现金均为净值账本的内部资产。到账毛额及其现金利息留在现金中，所有策略采用同一分派口径。区间内缺除息日 K 线，或境内 ETF 缺登记日 K 线时，程序拒绝使用该分派。

报告保存档案指纹、分派币种和实际到账记录。美国 MA200 在已声明的除息日，用前一交易日收盘价除以扣除每份分派后的参考价，累计调整当日及后续的信号价格。信号仍在下一交易日开盘执行，成交和持仓估值各用原始开盘价和收盘价。运行卡记录 `signal_price_basis`，MA200 日账本记录 `signal_close`。档案覆盖范围应包括预热区间，适用口径为所附现金分派。

[VOO 分派档案](v1_2/examples/voo-cash-distributions.json)收录 Vanguard 十年窗口返回的 40 笔收益分派，除息日为 2016-12-22 至 2026-09-28。档案保存来源及原始证据的 SHA-256。固定分段可按以下命令复跑，命令新建独立目录保存输入与输出。

```sh
mkdir -p work
voo_run=$(mktemp -d "$PWD/work/voo-replay.XXXXXX")
mkdir "$voo_run/actions"
cp v1_2/examples/voo-cash-distributions.json "$voo_run/actions/VOO.json"
VIBE_CASH_DISTRIBUTIONS="$voo_run/actions" ./scripts/vibe v1_1.etf_backtest VOO \
  --start 2024-01-02 --holdout-start 2025-01-02 --end 2026-11-30 \
  --output "$voo_run/holdout"
```

复核范围和实际结果见 [V1.2 验收](outputs/Vibe-Research-V1.2-验收.md#2026-12-06-voo-现金分派与-ma200-复跑)。新窗口若超出已核验期间，应先补查分派。

分派再投资、预扣税和拆合股另待核验。`prefunded` 模型在第 1 根交易日一次性外部注资，再按预先确定的第 1、21、41、61、81、101 根交易日分六批部署，未使用现金留在账本中。

## 监控数据库备份与恢复

备份使用 SQLite 一致性快照，包含已提交的 WAL 事务。恢复目标必须是未使用的文件。先用独立数据库核验恢复，再按需要将服务指向新库。已受理的通知回执保留，旧库的待发消息在恢复库标为 `RESTORED_HELD` 并记入审计，以便人工复核时效及送达状态。

```sh
mkdir -p work/v1_2/backup
python -m v1_2.maintenance backup work/v1_2/monitor.sqlite3 work/v1_2/backup/snapshot.sqlite3
python -m v1_2.maintenance restore work/v1_2/backup/snapshot.sqlite3 work/v1_2/backup/recovered.sqlite3
python -m v1_2.monitor health --db work/v1_2/backup/recovered.sqlite3
```

监控数据库、备份和恢复库只保存到用户私有本地路径。上游证券账户台账与研究档案仍由上游管理。

### 监控数据留存

SQLite 轮转必须先写出完整归档，再按带时区的截止时间清理。旧轮询、数据源尝试和策略评估可以清理，活跃事件和 `PENDING` 通知会保留，归档文件用于回溯或恢复。通知历史只在不再关联待发通知时清理。

```sh
python -m v1_2.maintenance prune work/v1_2/monitor.sqlite3 \
  work/v1_2/backup/pre-prune-2026-12-01.sqlite3 \
  --before 2026-12-01T00:00:00+08:00
```

命令会拒绝无时区截止时间、源库与归档路径相同或已存在的归档路径。清理完成后使用归档或独立恢复库执行健康检查，确认结果再切换运行路径。

### 公告监控

使用 `./scripts/vibe monitor run --announcement-symbol 563360 --announcement-symbol 159915 --announcement-symbol 520500 --announcement-symbol 601899` 查询三只核心 ETF 和紫金矿业。也可通过 `VIBE_ANNOUNCEMENT_SYMBOL=563360,159915,520500,601899` 设置。已实测的股票包括 601899 和 300750。基金使用对应交易所的基金公告栏目。股票沿用现有上游公告接口。沪市使用来源分类，深市依据标题规则。

Worker 每轮最多查询一个到期标的，各标的独立保存每小时查验结果。首次成功读取近期公告的第一页并建立基线，后续按原记录 ID 去重。原始响应按证券代码保存在 SQLite 同目录的 `announcement-sources`。Dashboard 从报告显示各标的最近五项及查验状态。Shadow 中保留本地记录，正式提醒依照现有启用流程。

## 配置、台账与测试通知

- 同轮多个 S1 标的单笔资金通过时，Worker 还会用同一份确认台账联审总金额、类别、替换互斥、现金及风险预算。S1-A、S1-B 对同一标的只计一笔，金额与压力损失分别取两路较大值。联审未通过时，当轮有关候选的资金状态为待分配复核。 前轮仍活跃的候选也参与联审。同一路径有较新的评估时采用新结果。发生冲突时，尚在投递队列中的旧资金通过提醒会被暂停，并记录原因。
- S1 结构失效后，Worker 读取 SQLite 的失效时间。同标的同路径若只有失效前完成的 5 分钟 K 线，即使报价回升也显示 `REENTRY_WAIT`，等失效后首根完整 K 线才能重新评估。
- [策略配置](v1_2/strategy-v3.5.json) 记录 V3.5 目标、正式条款核对状态和工程假设。用 `VIBE_MONITOR_CONFIG` 指向本地副本。正式通知同时要求规则、真实盘中数据及手机通知验收通过。
- `VIBE_LEDGER_PATH` 默认为 `.local/ledger.json`。确认字段包括 `confirmed`、带时区的 `confirmed_at`、`currency`（CNY）、`global_book_complete`、`leverage`、`positions`（证券及合计数量）、`fills`（每笔含 `symbol`、`deployed_cny`，本轮卖出仍占累计额度）及风险额度 `pending_cny`、`remaining_loss_budget_cny`、`open_risk_cny`、`remaining_theme_budget_cny`。其中 `pending_cny` 只录入尚未从券商可用现金扣除的计划预留。可用 `pending_orders` 逐笔列出同一资金账户尚未成交的买入委托，每笔填写 `order_id`、`symbol`、含费用的剩余金额 `remaining_cny` 和布尔值 `cash_already_reserved`。已冻结和未冻结委托均占用阶段、所属类别及组合权益预算。未冻结委托的金额合计须与 `pending_cny` 一致。旧字段 `cash_cny`、`global_nav_cny`、`global_equity_cny` 仍可供无账户快照的 Shadow 审核。
- `VIBE_STOCK_API_BIN` 可指定本地 stock-api 2.7.5。其核验过的行情响应缺少完整时间戳和盘口，只记录补充证据。
- `python -m v1_2.monitor notify-test --channel macos --db work/v1_2/notify-test.db` 提交一条系统测试通知。使用已配置的飞书 bot 时，将 `VIBE_LARK_USER_ID` 设为自己的受控收件人，再指定 `--channel lark`。Mac 或飞书提交回执与手机实际送达分别验收。Lark TEST 遇到超时等临时错误，会按发送队列的退避间隔使用同一消息键继续尝试，最多五次。未配置收件人、CLI 缺失或钥匙串未初始化时记录对应原因并结束该次测试。

远程通知默认关闭。可以把同一 outbox 接到飞书自定义机器人 Webhook 或 Telegram Bot API。密钥和地址只通过环境变量提供，不写入仓库、SQLite 回执或日志。

```sh
# 飞书群机器人 Webhook
export VIBE_NOTIFY_CHANNEL=lark-webhook
export VIBE_LARK_WEBHOOK_URL='https://open.feishu.cn/open-apis/bot/v2/hook/REDACTED'
./scripts/vibe monitor notify-test --channel lark-webhook --db work/v1_2/notify-test.db

# Telegram Bot API
export VIBE_NOTIFY_CHANNEL=telegram
export VIBE_TELEGRAM_BOT_TOKEN='BOT_TOKEN'
export VIBE_TELEGRAM_CHAT_ID='CHAT_ID'
./scripts/vibe monitor notify-test --channel telegram --db work/v1_2/notify-test.db
```

测试命令会把 `[TEST]` 消息放入隔离 SQLite，记录 HTTP/API 回执，并沿用现有退避重试。`ACCEPTED` 只表示服务端接受请求，手机或客户端实际显示仍需人工回读。监控进入 `enabled` 模式时，`lark-webhook` 和 `telegram` 可以作为远程通知通道使用。未设置变量时，测试会写入脱敏配置错误并结束，不会发送请求。

后台在 A 股与港股共同开市时采集恒生创新药指数成分报价。使用前一港股交易日的官方披露成分和昨收，校验全体报价的证券、HKD、昨收和源时间，再比较相邻 5 分钟窗口的上涨家数。Dashboard 标注成分报告日期，缺项时显示待核验。Dashboard 另显示东方财富的 520500 参考净值观察，含整条行情的更新时间和过期状态。策略所需的参考净值时点仍需单独核验。

后台在港股常规收盘后至少 15 分钟核验恒生创新药指数收盘参与度。指数公司成分报告和腾讯收盘快照逐只一致时，Dashboard 显示带日期的上涨、下跌和平盘数量。报告保留原始 PDF 指纹和报价时间范围。待核验结果每隔至少 10 分钟重试，完整记录在相同交易日内复用。 完成同日收盘核验后，520500 的 S2、S3 诊断会比较同一指数成分名单的连续两个港股收盘。只有上涨家数增加且多于下跌家数，才满足收盘参与度条件。收盘诊断独立于盘中策略；盘中参与度与 IOPV 仍需相应时段的证据。

### 账户证据与资金审核

上游持仓读取只连接本机回环地址。账户快照由本地对账数据提供，整个工作流使用用户确认的范围，确认权益和现金来源需能回溯。以下命令分别检查证券合计和账户快照，`accounts` 输出的总额只用于本地复核。

```sh
python -m v1_2.portfolio export --token-file "$VIBE_RESEARCH_HOME/.local/api.token" .local/holdings-snapshot.json
python -m v1_2.portfolio reconcile .local/holdings-snapshot.json .local/ledger.json
python -m v1_2.accounts .local/accounts.json .local/holdings-snapshot.json .local/ledger.json
```

- 工作台有自定义端口时用 `--port`，token 路径跟随工作台实际数据目录。导出的交易流水和账户快照保留在私有忽略目录。
- 台账用 `account_scope` 明确列出全部账户，格式为账户别名到 `broker` 或 `bank` 的映射。券商别名与上游交易行的 `account` 一致，且用 `funding_account` 指定该策略实际使用的券商。按账户核对上游流水，合计数量同时与台账和上游持仓视图核对。
- `accounts.json` 根字段为 `version: 1`、`accounts`、`marks`、`fx_cny_per_unit`。以下为字段格式示意，示意的金额与日期不代表真实账户。

```json
{
  "version": 1,
  "accounts": {
    "broker-alias": {
      "as_of": "2026-12-01T10:00:00+08:00",
      "source_ref": "statement-reference",
      "long_only": true,
      "positions": {"VOO": "2.5"},
      "cash": {"CNY": {"total": "25000.00", "available": "24000.00"}}
    }
  },
  "marks": {
  "VOO": {"as_of": "2026-12-01T10:00:00+08:00", "source_ref": "price-reference", "currency": "USD", "price": "400"}
  },
  "fx_cny_per_unit": {
    "USD": {"as_of": "2026-12-01T10:00:00+08:00", "source_ref": "fx-reference", "rate": "7"}
  }
}
```

支持 CNY、HKD、USD。账户、证券估值和汇率记录必须共享同一个带时区的 `as_of` 截点，来源可以不同，截点不能混用。现金总额与证券市值按汇率折为人民币并计算净值。权益上限暂按证券市值全额计入，资金预留只用指定券商的 CNY 可用现金。快照只覆盖已确认的纯现金与无杠杆多头证券，尚未覆盖负债、现金流对账或收益归因。

复核后将 `holdings_sha256` 与 `snapshot_sha256` 分别写入台账的 `upstream_holdings_sha256` 和 `account_snapshot_sha256`。正式模式要求两份已绑定的证据都新鲜、匹配。账户范围、持仓、行情、汇率缺失或过期时，资金审核保持待核验。资金审核输出只记录证据状态和指纹。

```sh
VIBE_HOLDINGS_VIEW=.local/holdings-snapshot.json VIBE_ACCOUNTS_SNAPSHOT=.local/accounts.json python -m v1_2.monitor once
```

### 核心 ETF 披露对比

Dashboard 的对比表列出三只核心 ETF 的三个月净值收益、各自业绩比较基准收益、跟踪差以及管理费和托管费年率。收益和费率各有报告期末及原始披露链接。跟踪差按同期净值收益减基准收益计算。样本年化跟踪误差使用逐日净值收益减指数收益的样本标准差乘以 √252，表内标注收益观测数。三只基金的指数序列均按三季报披露基准核对。恒生创新药用恒生指数公司发布的港元指数及中国外汇交易中心发布的港元人民币中间价折算。表中同时保留各基金独立的样本窗口。 恒生创新药仅比较沪港双方均为相邻交易日的收益，每个窗口保留被排除的日期区间。 收盘折溢价表用同日未复权收盘价与发布的基金份额净值计算，列出样本交易日数和样本中位数。成交额为表中最后一个交易日的供应商收盘快照。

```sh
./scripts/vibe v1_2.etf_comparison --as-of 2026-12-05
```

### 核心 ETF 参考组合的历史风险

```sh
./scripts/vibe v1_1.portfolio_risk --core --start 2026-09-01 --end 2026-12-04 --out work/core-etf-risk
```

报告按假设固定权重计算 563360、159915 和 520500 的相关性与方差贡献。使用共有且完整的沪深交易日，记录每只 ETF 的腾讯原始响应指纹。腾讯未返回前复权序列时标记其普通日线口径。报告使用价格收益，完整现金分派和实际账户风险仍待核验。

可在该命令加入 `--reviewed-actions v1_2/examples/core-etf-actions-20261204.json`，对核验过现金分派且未发生份额变动的窗口，统一按未复权收盘价和除息日收盘再投资计算总回报。报告保存查验清单的指纹。该清单的核验窗口为 2026 年 9 月 1 日至 12 月 4 日。


### 历史净值与投资收益

把各估值时点的上游持仓视图、账户快照和已绑定指纹的确认台账归档在私有目录。现金流水用下列标准 CSV 表头，可由银行或券商账单整理。命令输出为本地私人数据。

```csv
id,at,account,currency,kind,amount,pair,source_ref,fx_cny_per_unit,fx_as_of,fx_source_ref
```

- 需要逐笔核对卖出到账时，可在现金 CSV 增加可选列 `trade_id`，在对应的 `trade` 行填写上游成交 ID。其余行留空。每个成交 ID 最多出现一次。
- 每行记录唯一 ID、带时区的入账时间、账户别名、原币种、类型、带符号金额和来源。估值窗口内的所有现金变化都应录入，包括结算和费用。完整流水可只有表头，表示该期间没有现金变化。
- `deposit` 和 `withdraw` 是跨出组合范围的资金流，分别为正数和负数。`income`、`fee` 和 `trade` 是组合内收益、费用和交易结算。仅非人民币外部资金流填写三项 FX 字段，按流入/流出时人民币每单位原币的汇率计量。估值时点发生的外币资金流使用该快照的同一汇率，即使余额已经取空，也在快照保留该汇率。
- `transfer_out` 与 `transfer_in` 使用相同 `pair`，两账户、同币种、等额反向。`fx_out` 与 `fx_in` 使用相同 `pair`，同一账户内的不同币种。两条腿须落在同一估值区间，暂缺在途资产建模。
- 每个估值点固定组合范围，并使用同一时点的所有账户余额。持仓视图日期对应估值日，确认台账可稍后录入。现金流水覆盖第一个时点之后至最后一个时点，包含末点的流水。归档前由用户核对流水完整性及分类，可用 `shasum -a 256 .local/history/cash.csv` 取得校验指纹。

在私有目录创建清单，路径相对于清单。以下使用历史日期示意。

```json
{
  "version": 1,
  "journal_confirmed": true,
  "cash_journal": "cash.csv",
  "cash_journal_sha256": "<reviewed-csv-sha256>",
  "checkpoints": [
    {"at": "2025-01-01T15:00:00+08:00", "ledger": "open-ledger.json", "holdings_view": "open-holdings.json", "accounts_snapshot": "open-accounts.json"},
    {"at": "2026-01-01T15:00:00+08:00", "ledger": "close-ledger.json", "holdings_view": "close-holdings.json", "accounts_snapshot": "close-accounts.json"}
  ]
}
```

```sh
python -m v1_2.performance .local/history/manifest.json
```

报告先逐区间核对每个账户、每个币种的期初现金加流水是否等于期末现金。通过后提供估值序列、扣除净出入金的人民币投资盈亏、TWR 和资金加权收益 XIRR。估值点视为该时点的资金已入账。缺少资金流时点估值时只给链式 Modified Dietz 近似值，按区间内实际时间做权重。XIRR 复用上游按中国时区归日及 365 天年化的求解器，多次符号切换的资金序列暂不发布单一 XIRR。现金对账验证金额一致性，流水的范围和分类依赖已确认的账单。[CFA Institute 收益计算说明](https://www.gipsstandards.org/standards/gips-standards-for-firms/gips-standards-handbook-for-firms/)

历史风险使用已对账的精确时间加权收益路径。最大回撤按记录的估值点计算。年化波动率至少需要两段等时刻、连续沪深交易日收益，用样本标准差乘以 √252。这是沪深交易日采样口径。估值点不足、缺交易日或使用 Modified Dietz 时，波动率显示待核验。

### ETF 穿透与组合重叠

用公开披露查看公司敞口、基金之间的已披露重叠、投资归属国与行业覆盖。报告区分基金实际持仓和未覆盖权重，支持两条输入路径。

```sh
# 用公开参考组合核查
python -m v1_2.exposure --disclosures .local/fund-filings

# 用历史收益清单里一个已确认的估值点。将该点单独保存为 point.json。
python -m v1_2.exposure --disclosures .local/fund-filings --checkpoint .local/history/point.json
```

也可用 `--portfolio` 读取一份本地十进制权重 JSON，例如 `{"159915":".40","159819":".30","515880":".30"}`。现金用键 `__CASH__`，总权重须为 1。个人报告含敞口与快照指纹，留在本地。使用 `--checkpoint` 时，报告日期来自已对账的估值点，权重直接用同一估值的人民币市值计算。

- 公开案例采用原风险面板的 VOO 35%、QQQM 35%、NVDA 15%、GOOGL 15%。手动保存 SEC 完整申报为 `VOO.txt` 和 `QQQM.txt`。解析时校验基金系列、净资产分母、持仓日和申报日。复核样本可从下面两份公开文件下载。[VOO 原始申报](https://www.sec.gov/Archives/edgar/data/36405/000003640526000657/0000036405-26-000657.txt) · [QQQM 原始申报](https://www.sec.gov/Archives/edgar/data/1378872/000137887226001969/0001378872-26-001969.txt)
- 已核验的基金行业汇总可用于 `sector_caps`，例如 `CSRC:C` 表示证监会制造业，`BICS:Health Care` 表示彭博医疗保健。每种分类独立计算覆盖区间。行业汇总与股票总额有冲突时显示待核验。压力情景的 `sectors` 也可引用同一基金分类，例如 `CSRC:C`。未分类权益按情景内冲击的上下界估算。混合分类体系，或与发行人、主题冲击叠加时，需要证券级重叠证据才能给出区间。
- 六只境内上市基金季报的股票总额和净资产总额也用于权益风险计算。权益限额采用已知股票权重，发行人限额采用已披露的持仓明细。各基金报告保留对应 PDF 页码。
- 563360、159915、520500 也收录了 2026 年中期报告的全部股票投资明细。程序以逐项公允价值除以基金净值计算权重，并核对明细总额。按估值日选择已发布且报告期最近的记录，各次报告分别保留覆盖范围。
- SEC 记录按披露 LEI 归并发行人，可用跨申报的一致 CUSIP 补身份。已核对的境内上市基金季报覆盖 159915、159819、515880、512480、520500 和 563360 的前十大。境内和港股证券代码各按上市市场识别。同一港股可合并直接持仓与 ETF 内持仓。百济神州、恒瑞医药及复星医药按已核对的公告归并沪港证券，估值日达到公告发布日期才使用映射。其余跨上市地身份仍待核验。行业仅显示已核验分类，投资归属国沿用申报口径。
- 重叠是共同发行人权重逐项取较小值后求和，保留两只基金各自的持仓日。报告不把部分披露重标为 100%。默认最多接纳 120 天前的持仓，且已在报告日公布。可用 `--max-age-days` 调整研究时效。衍生品、现金工具与未披露成分保留缺口。
- 设置 `VIBE_FUND_DISCLOSURES=.local/fund-filings` 再运行 `python -m v1_1.run_audit`，公开参考风险页会显示已识别公司敞口和基金披露重叠。账户估值点不会写入该公开参考页。

### 组合风险预算与压力情景

在本地 JSON 写入自己的风险政策，再用同一份穿透数据评估。以下阈值和冲击只用于演示。

```json
{
  "version": 1,
  "limits": {
    "min_cash_weight": ".05",
    "max_equity_weight": ".95",
    "max_security_weight": ".40",
    "max_issuer_weight": ".20",
    "sector_caps": {"Information Technology": ".40"},
    "theme_caps": {"sample_semiconductor": ".35"},
    "max_tactical_weight": ".10",
    "require_no_account_leverage": true,
    "max_drawdown": ".20"
  },
  "themes": {"sample_semiconductor": ["LEI:549300S4KLFTLO7GSQ80", "LEI:549300WV6GIDOZJTV909"]},
  "tactical_symbols": [],
  "scenarios": {
    "market_and_technology": {"equity": "-.20", "sectors": {"Information Technology": "-.30"}},
    "issuer_loss": {"issuers": {"LEI:549300S4KLFTLO7GSQ80": "-.50"}},
    "usd": {"fx": {"USD": "-.10"}}
  }
}
```

```sh
# 公开参考组合
python -m v1_2.exposure --disclosures .local/fund-filings --risk-policy .local/risk-policy.json

# 私有估值点及以同一点收尾的现金流历史
python -m v1_2.exposure --disclosures .local/fund-filings --checkpoint .local/history/point.json --risk-policy .local/risk-policy.json --performance-history .local/history/manifest.json
```

- 公司、行业、主题的预算比较基于可见多头净值权重。已知权重超限就标为 `BREACH`。即使把未分类份额加进来仍在限额内才标为 `PASS`。介于两者之间是 `UNKNOWN`。主题由用户给出的发行人名单定义。战术标注按证券汇总，`tactical_symbols: []` 表示已经明确确认无战术仓。
- 现金比例用组合现金合计。监控的可用现金仍由券商与可用资金的独立审核处理。账户无杠杆检查只接受已对账快照，基金内嵌杠杆仍待核验。
- 只有历史最后一个估值点的时点和两份证据指纹与当前估值点一致，且区间收益均为精确 TWR，才评估回撤上限，回撤只覆盖归档估值时点。金额对账失败时继续报告当前敞口，回撤标为未知。
- 多头冲击按发行人、主题、行业、市场的顺序选择一个幅度，高优先级覆盖低优先级。配置冲突的主题震幅会报错。未分类资产形成条件冲击区间。FX 情景独立，只衡量已对账现金和证券按估值币种的人民币折算。当前模型尚未计算衍生品、套保、经济汇率敞口和冲击时流动性，情景区间不代表整体经济损失边界。

这份政策报告为本地研究与人工复核输入。当前监控的正式提醒与资金放行条件仍由原有审核处理。

### 假设买卖与人工决定

买入前复核复用已对账估值点和本地风险政策。将候选标的的带时区行情及来源加入该估值快照的 `marks`，再确认并绑定快照指纹。使用确认台账的 `funding_account` 和 `pending_cny`。当前计算适用于境内证券的人民币现金账户。示例中的成交价、费用、数量和风险参数均为假设。

```json
{"symbol":"159915","track":"strategic","units":"700","fill_price_cny":"5.01","fee_cny":"5"}
```

```sh
umask 077
python -m v1_2.decision preview .local/proposal.json --checkpoint .local/history/point.json --risk-policy .local/risk-policy.json --disclosures .local/fund-filings > .local/review.json
```

- 报告按估值快照的市价计算新增敞口，按输入的假设成交价和费用扣减现金，展示买入前后的同口径净值、证券权重、风险预算和压力情景。券商账户的可用现金与总组合现金比例各自审核。可用 `--performance-history` 加入与当前估值点绑定的历史回撤，两侧都沿用该历史数据。
- 减仓及卖出预览在提案中将 `side` 设为 `SELL`，数量、假设价格和费用字段沿用买入格式。券商快照可在 `funding_account` 对应的账户记录中提供 `sellable_positions`，格式为证券代码到可卖股数。缺少可卖数量时保持待核验。超过该账户持仓或可卖股数时阻断。预计回款参与组合净值推算，可用现金按已确认余额与预留资金计算。
- 买入的 `tactical` 会检查 S1 标的、交易单位及现有资金规则。可在候选中给出 `gap_exit_price_cny` 和 `gap_exit_fee_cny` 用于手工跳空情景计算，真实盘中信号仍须单独核验。战略配置使用组合预算，免用 S1 资金规则。
- `BLOCKED` 表示模型触发资金或组合硬限额。`PENDING_VERIFICATION` 表示缺证据、缺政策或无法确认界限。`REVIEW_READY` 表示提案通过了本次已配置的检查，可以交由人工复核。工具不下单，正式监控审批保持原流程。

决定单独保存。可选动作包括 `BUY`、`HOLD`、`REDUCE`、`SELL`、`WAIT`、`UNABLE_TO_JUDGE`。请填 `action`、`reason`、`thesis`、`valuation_condition`、`expected_return_basis`、`opportunity_cost_vs_voo_qqqm`、`next_review_date`，以及四组非空文字列表 `assumptions`、`counterevidence`、`kill_criteria`、`source_refs`。未完成的研究可以如实说明待验证。归档保留实际复核状态和原始内容指纹。

```sh
python -m v1_2.decision record .local/manual-decision.json --review .local/review.json
# 将下一行的文件名替换成上一次 record 返回的 revision_file。
previous_decision=".local/decisions/previous-revision.json"
python -m v1_2.decision record .local/revised-decision.json --review .local/revised-review.json --previous "$previous_decision"
python -m v1_2.decision verify "$previous_decision"
```

每次保存都追加一个归档版本，文件只对本机用户可读。校验可检查当前版本指向的祖先以及它们的 SHA-256，当前版本指纹可用于独立留存。归档保留在私有忽略目录。

### 成交后复盘

用原始人工决定版本、该版本引用的期初估值点和后来已确认的期末估值点复盘。原券商账户和证券从证据确定。导出上游流水后，人工把已核对的账单成交 ID 与真实成交时点填入本地文件。上游录入时间只用于台账管理。以下为格式示例。

```json
{
  "version": 1,
  "status": "CONFIRMED",
  "source_refs": ["broker-statement-reference"],
  "fills": [{"trade_id":"upstream-trade-id","executed_at":"2026-12-01T14:21:00+08:00","source_ref":"fill-line-reference"}]
}
```

```sh
umask 077
decision_revision=".local/decisions/original-revision.json"
python -m v1_2.retrospective "$decision_revision" .local/execution.json --opening .local/history/opening-point.json --closing .local/history/closing-point.json --decision-archive .local/decisions > .local/outcome.json
# 若决定已经有后续版本，请将下一行改为当前最新归档。
previous_revision="$decision_revision"
python -m v1_2.decision record .local/revisited-decision.json --review .local/review.json --previous "$previous_revision" --retrospective .local/outcome.json
```

- `PENDING` 表示待核对，`CONFIRMED_NO_FILL` 表示已经核对账单且未成交。这两种状态的 `fills` 必须为空。发现可能相关的同账户买入但未关联时，继续保留待核验。手工勾选的成交须与期末已确认流水中的账户、证券、买入类型和日期匹配，且发生在所选决定之后。
- 复盘减仓或卖出决定时，使用归档的卖出预览，并在 `fills` 内列出卖出成交。报告对照计划股数和假设价格，计算实际净回款、成交价差、相对决定时市价的净回款差及账户余量。可在成交证据中提供 `cost_basis_method`，取 `fifo` 或 `average`。程序用上游成本引擎按账户重放相关流水，依照已录入的日期及顺序计算分摊成本和已实现盈亏，保留引擎指纹。缺历史成本或费用时继续标记待核验。
- 报告以明确关联的成交份额为范围。已验证的未平仓份额可按期末市价拆出价格变动、实际成交相对估值点的价差与费用。卖出可用可选的 `exits` 列表确认，字段和 `fills` 一致，每笔引用账单与实际成交时间。若券商账户期初该证券为零、窗口内的全部买卖均已关联，程序以净卖出回款加剩余持仓市值，再减去含费买入成本。全部卖出显示 `REALIZED`，部分卖出显示 `PARTIALLY_EXITED`。缺费用、既有仓位、拆股、分红、补录早期交易或成交归属未齐时保留待核验。收益来自盈利增长、估值变化还是市场因素仍需要独立研究证据。
- 成交复盘可加 `--settlement-history .local/history/manifest.json`。程序复用现金流水总额对账，核对复盘两端估值点的指纹，并按成交 ID、券商账户、人民币币种、净回款和入账时间核对到账记录。部分匹配时单列已核对金额和剩余待核验成交。
- 可用 `--benchmark` 提供用户已确认的人民币总回报序列。格式为 `version: 1`、`confirmed: true`、`basis: "TOTAL_RETURN_CNY"`、`weights` 和 `observations`。权重例为 `{"VOO":".70","QQQM":".30"}`。每个观测含带时区的 `at`、`source_ref`、`VOO` 和 `QQQM` 的总回报值。每笔成交和期末都要有同期观测。以每笔实际含费投入为基准资本，按给定比例买入后持有，缺观测时基准差额保持未知。
- 归档时成交报告必须指向本决定链上存在且内容一致的原始版本。后续决定和复盘追加为新版本。指定 `--decision-archive` 后，已经被其他决定链关联的成交 ID 会保持待核验，不会重复归因。既有仓位的批次成本分摊、基本面收益归因及真实账单验收仍待完成。

### 决策复查清单

默认将每条决定的 `next_review_date` 作为复查日。清单按上海日期显示今日、逾期、待到期。改期请在同一决定链追加版本。要结束跟踪，在新版本的手工决定中加入 `"review_state": "CLOSED"`，这时可以省略 `next_review_date`。恢复时填写 `"review_state": "OPEN"` 和新的日期。

```sh
python -m v1_2.review_agenda --archive .local/decisions
python -m v1_2.monitor once --decision-archive .local/decisions
python -m v1_2.monitor health
```

把 `--decision-archive .local/decisions` 加到原后台启动命令，或设置 `VIBE_DECISION_ARCHIVE`，可让后台在交易日和休市时统一更新。复查只看最新的可验证版本。损坏的最新版单独计为未核验，归档目录不可读时标为不可用。

浏览器和健康摘要只显示数量。单条复查、标的和归档文件可在本地 CLI 查看。同一决定同一天只产生一个本地事件，改期或关闭会更新旧记录。复查事件留在私有 SQLite，本地发送器始终排除这一类型。

### 将上游研究绑定至决定版本

在上游工作台找到已完成校验的运行 ID。以下命令仅从本机回环 API 读取，不会发起研究。用工作台实际的 token 文件，自定义端口可指定 `--port`。报告和证据正文写入私有快照，终端只返回元数据。

```sh
run_id="run-id-from-workbench"
python -m v1_2.research_snapshot capture "$run_id" --token-file "$VIBE_RESEARCH_HOME/.local/api.token"
```

`capture` 返回 `snapshot_file` 和 SHA-256。可用 `inspect` 校验文件及查看摘要。把已实际用于决定的同标的快照用 `--research-snapshot` 传给 `decision record`。可以重复使用该参数引用不同运行。同一运行在同一决定版本只能引用一个快照。已有决定可追加新版本，保留原先引用。

```sh
# 替换为 capture 返回的实际快照路径。
snapshot=".local/research/snapshot-fingerprint.json"
python -m v1_2.research_snapshot inspect "$snapshot"
python -m v1_2.decision record .local/manual-decision.json --review .local/review.json --research-snapshot "$snapshot"
# 替换为 record 返回的归档文件。
revision=".local/decisions/decision-revision.json"
python -m v1_2.decision verify "$revision" --research-archive .local/research
```

可对照同标的、同市场且按完成时间排列的两次归档。

```sh
python -m v1_2.research_snapshot compare "$earlier_snapshot" "$later_snapshot"
```

比较按字段、期间、来源、端点、单位、币种、复权和记录键对齐。输出保留证据编号和数值，并把同口径冲突列为待核验。来源换了会产生对应证据的新增或移除。无法确认在各自研究结束之前取得的证据不参与数值比较。

已通过校验的运行仍可能处于 `incomplete`。摘要分别保存运行状态、证据覆盖、缺失取数时间和运行结束后补取的条数。一份后来才归档的材料可以用于新版本，无法作为以前版本的已归档依据。内容指纹用于复核版本一致性。附加研究不改变原资金、风险或交易审批状态。

### 估值及长期收益情景

将同一份已归档研究快照与本地估值计划一起输入。计划用 `price_evidence_id` 和 `earnings_evidence_ids` 明确选择价格及四个连续季度的基本 EPS。需确认每股股本口径可比。估值时间 `valuation_at` 带时区，晚于归档时间，报价的新鲜度由 `max_quote_age_days` 设置。结果保存在本地。

```sh
umask 077
python -m v1_2.valuation .local/valuation-plan.json --research "$snapshot" > .local/valuation-report.json
```

计划格式示意。示例增长率、倍数、分红、基准和折现率均为假设。

```json
{
  "version": 1, "symbol": "NVDA", "valuation_at": "2026-12-02T10:00:00+08:00",
  "price_evidence_id": "price-id", "earnings_evidence_ids": ["q1-id","q2-id","q3-id","q4-id"],
  "share_basis_confirmed": true, "max_quote_age_days": 7,
  "eps_adjustment": {"value":"0","reason":"示例未作正常化调整"},
  "fcfe_per_share": {"value":"6","reason":"示例的每股股东自由现金流假设"},
  "scenarios": {
    "bear": {"earnings_growth":"0","valuation_pe":"12","exit_pe":"12","payout_ratio":".1","fcfe_growth":"0","discount_rate":".15","terminal_growth":".03"},
    "base": {"earnings_growth":".1","valuation_pe":"16","exit_pe":"16","payout_ratio":".1","fcfe_growth":".1","discount_rate":".12","terminal_growth":".03"},
    "bull": {"earnings_growth":".2","valuation_pe":"20","exit_pe":"20","payout_ratio":".1","fcfe_growth":".2","discount_rate":".10","terminal_growth":".03"}
  },
  "benchmark": {"currency":"USD","weights":{"VOO":".7","QQQM":".3"},"annual_returns":{"VOO":".06","QQQM":".08"}},
  "permanent_earnings_impairment": ".5",
  "sensitivity": {"discount_rates":[".10",".12",".14"],"terminal_growth_rates":[".02",".03",".04"]}
}
```

- `--reported-financials` 可输入从发行人披露整理的四季基本 EPS 和非 GAAP FCF。程序核对标的、币种、报告期、发布日期和 EPS，保留每季来源链接。CLI 不联网核验用户提供的链接。[NVDA 四季披露示例](v1_2/examples/nvda-fy27q3-financials.json)
- A 股累计基本 EPS 可采用 `earnings_basis: ANNUAL_PLUS_CURRENT_YTD_LESS_PRIOR_YTD`。提供上年全年、本期累计、上年同期累计的三个 `eps_basic_cum` 证据编号，确认股本口径可比，并通过 `--reported-financials` 提供三份预先核对的公告摘录。结果显示为滚动近似值，公告页码及原档指纹随估值归档保存。见 [601899 公告摘录](v1_2/examples/601899-issuer-cumulative-eps.json)。
- 正常化 EPS、PE 估值、DCF 及反向 DCF 各自保留输入口径。DCF 按 5 年显式股东现金流和终值计算，反求前 5 年增长率的范围为 −99% 至 200%。当没有明确 FCFE 假设时，已披露历史 FCF 仍可查看，DCF 保持待核验。
- 3／5／10 年场景按中途年度分红和期末退出价值计算 IRR，使用 365 天等间隔。VOO／QQQM 基准用同币种、用户指定总回报假设及买入持有权重。场景计算暂未纳入税费和汇率变化。永久损失压力以 Bear 第 5 年退出价为基础，在盈利永久折损情形下重算退出价。

### 估值归档与决定版本

普通估值命令可生成即时报告。需要留证时，用 `valuation_archive capture` 保存原始计划、可选的发行人财报输入、完整估值结果和研究快照指纹。原文件改动后，归档仍使用当时的输入。

```sh
python -m v1_2.valuation_archive capture .local/valuation-plan.json --research "$snapshot"
# 将路径替换为 capture 返回的 snapshot_file。
valuation_snapshot=".local/valuation/valuation-fingerprint.json"
python -m v1_2.valuation_archive verify "$valuation_snapshot" --research-archive .local/research
umask 077
python -m v1_2.decision preview .local/proposal.json --checkpoint .local/history/point.json --risk-policy .local/risk-policy.json --research-snapshot "$snapshot" --valuation-snapshot "$valuation_snapshot" > .local/review.json
python -m v1_2.decision record .local/manual-decision.json --review .local/review.json --research-snapshot "$snapshot" --valuation-snapshot "$valuation_snapshot"
# 将路径替换为 record 返回的 revision_file。
revision=".local/decisions/decision-revision.json"
python -m v1_2.decision verify "$revision" --research-archive .local/research --valuation-archive .local/valuation
```

买入预览同时指定两份快照后，会以假设成交价加每股费用重算三情景安全边际、回报率和相对 VOO／QQQM 的差值，并保留资金和风险政策的审核结果。保存这份预览时传入同一估值和研究快照。归档及回读核对计算结果与记录。

如需带上发行人财报，将估值时用的 `--reported-financials` 同样传给 `capture`。决定绑定要求标的匹配、已归档于决定之前，并在该版本显式引用原研究快照。绑定和回读校验都会用原始输入重算，保留原来的审核状态。新版假设可以重新归档，旧版不会被替换。当前代码无法复现的模型版本会显式报错，原归档仍可留存。

```sh
python -m playwright install chromium
./scripts/vibe test

# 读取本机真实的报告再跑 Chromium 验收，可叠加 VIBE_BROWSER_CHROME=1 使用已安装的 Chrome。
VIBE_BROWSER_REAL_REPORTS=1 python -m pytest -q v1_2/tests/test_dashboard.py

# 在已安装上游 Node 依赖的目录，用真实本地 API 和隔离的合成数据测试账户链路。
VIBE_TEST_UPSTREAM_HOME="$VIBE_RESEARCH_HOME" python -m pytest -q v1_2/tests/test_accounts_integration.py v1_2/tests/test_retrospective.py

# 在独立验证环境安装上游完整依赖，再执行上游套件。
python -m pip install -r Vibe-Research/.agents/skills/data-access/scripts/requirements.txt
PYTHONPATH="$PWD/Vibe-Research" python -m pytest -q \
  Vibe-Research/calc/tests Vibe-Research/backtest/tests \
  Vibe-Research/.agents/skills/data-access/scripts/tests
```

旧版资料见 [V1.1.1 修复报告](outputs/Vibe-Research-V1.1.1-修复报告.md) 和 [V1.1 审计](outputs/Vibe-Research-V1.1-升级审计与验收.md)。
