# Vibe Research V1.2 个人扩展

基于 [Vibe Research](https://github.com/simonlin1212/Vibe-Research) 的本地投研与监控扩展。V1.2 默认运行 Shadow Mode。策略、回测、通知及其已验收范围见 [V1.2 验收报告](outputs/Vibe-Research-V1.2-验收.md)。

## 安装

监控和 Dashboard 使用 Python 3.12 标准库。回测、原版端点和浏览器测试使用锁定依赖。已有上游目录可直接复用。

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-v1.2.lock

# 已有上游 checkout 时，将该路径指向现有目录。
git clone https://github.com/simonlin1212/Vibe-Research.git Vibe-Research
git -C Vibe-Research checkout bc2923981ea675d8310e59f2f0f07f1973fac7e9
export VIBE_RESEARCH_HOME="$PWD/Vibe-Research"
export VIBE_RESEARCH_PYTHON="$PWD/.venv/bin/python"
```

## 启停与核验

从仓库根目录运行。首次使用可以执行 `probe`，交易时段走实时核验，收盘后取得报价并确认当日日 K。

```sh
python -m v1_2.monitor probe
mkdir -p work/v1_2
nohup python -m v1_2.monitor run </dev/null >>work/v1_2/monitor.log 2>&1 &
echo $! >work/v1_2/monitor.pid
python -m v1_2.monitor health
tail -f work/v1_2/monitor.log
```

停止时先用 `ps -p "$(cat work/v1_2/monitor.pid)" -o pid=,command=` 确认相应进程属于本项目，再执行 `kill -TERM "$(cat work/v1_2/monitor.pid)"`。SQLite 进程锁避免重复监控。健康检查返回当前心跳年龄、市场状态和最后有效行情时间。数据及日志位于本地 `work/v1_2/`。

```sh
python -m v1_1.run_audit
python -m v1_2.dashboard
# 随后浏览 http://127.0.0.1:5932/
python -m v1_2.replay --start 2026-11-30 --end 2026-12-01
```

Dashboard 仅监听本机回环地址并提供指定报告。Worker 自行运行，健康检查可通过 `v1_2.state.read_summary` 从 SQLite 只读取得，供将来的本地监控或 MCP 适配使用。2026 年以外的交易日历需先补齐并核验。

## 配置、台账与测试通知

- [策略配置](v1_2/strategy-v3.5.json) 记录 V3.5 目标、正式条款核对状态和工程假设。用 `VIBE_MONITOR_CONFIG` 指向本地副本。正式通知同时要求规则、真实盘中数据及手机通知验收通过。
- `VIBE_LEDGER_PATH` 默认为 `.local/ledger.json`。台账只有在用户确认并字段齐全时才可审核。字段包括 `confirmed`、带时区的 `confirmed_at`、`currency`、`cash_cny`、`pending_cny`、`remaining_loss_budget_cny`、`global_nav_cny`、`global_equity_cny`、`open_risk_cny`、`remaining_theme_budget_cny`、`global_book_complete`、`leverage`、`positions`（代码到数量）和 `fills`（含 `symbol` 和 `deployed_cny` 的本轮已确认投入，卖出不冲减）。台账限制文件权限并保存在忽略目录。
- `VIBE_STOCK_API_BIN` 可指定本地 stock-api 2.7.5。其核验过的行情响应缺少完整时间戳和盘口，只记录补充证据。
- `python -m v1_2.monitor notify-test --channel macos --db work/v1_2/notify-test.db` 提交一条系统测试通知。使用已配置的飞书 bot 时，将 `VIBE_LARK_USER_ID` 设为自己的受控收件人，再指定 `--channel lark`。Mac 或飞书提交回执与手机实际送达分别验收。

```sh
python -m playwright install chromium
python -m pytest -q v1_1/tests v1_2/tests

# 读取本机真实的报告再跑 Chromium 验收，可叠加 VIBE_BROWSER_CHROME=1 使用已安装的 Chrome。
VIBE_BROWSER_REAL_REPORTS=1 python -m pytest -q v1_2/tests/test_dashboard.py

# 在独立验证环境安装上游完整依赖，再执行上游套件。
python -m pip install -r Vibe-Research/.agents/skills/data-access/scripts/requirements.txt
PYTHONPATH="$PWD/Vibe-Research" python -m pytest -q \
  Vibe-Research/calc/tests Vibe-Research/backtest/tests \
  Vibe-Research/.agents/skills/data-access/scripts/tests
```

旧版资料见 [V1.1.1 修复报告](outputs/Vibe-Research-V1.1.1-修复报告.md) 和 [V1.1 审计](outputs/Vibe-Research-V1.1-升级审计与验收.md)。
