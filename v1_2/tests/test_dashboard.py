"""Chromium checks exercise the dashboard HTTP routes and JS together."""
from contextlib import closing, contextmanager
import csv
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from shutil import copyfile
from threading import Thread
from urllib.parse import urljoin, urlsplit
from urllib.request import urlopen

import pytest
from playwright.sync_api import sync_playwright

from v1_2.calendar import CN
from v1_2.dashboard import ROOT, portfolio_summary, server


@contextmanager
def browser_page(root, *, portfolio_checkpoint=None, performance_manifest=None, portfolio_disclosures=None,
                 portfolio_risk_policy=None, opportunity_pool=None, opportunity_research_archive=None):
    with server(0, root, portfolio_checkpoint=portfolio_checkpoint,
                performance_manifest=performance_manifest, portfolio_disclosures=portfolio_disclosures,
                portfolio_risk_policy=portfolio_risk_policy, opportunity_pool=opportunity_pool,
                opportunity_research_archive=opportunity_research_archive) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                options = {"channel": "chrome"} if os.getenv("VIBE_BROWSER_CHROME") else {}
                browser = pw.chromium.launch(**options)
                try:
                    page = browser.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
                    response = page.goto(f"http://127.0.0.1:{http.server_port}/v1_1/dashboard.html")
                    assert response.status == 200
                    for section in ("monitor", "cards", "backtests", "shadow", "risk"):
                        page.locator(f"#{section}[data-ready=true]").wait_for()
                    page.locator("#portfolio[data-ready=true]").wait_for()
                    yield page
                    assert not errors
                finally:
                    browser.close()
        finally:
            http.shutdown()
            thread.join()


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def get_json(http, path):
    with urlopen(f"http://127.0.0.1:{http.server_port}{path}") as response:
        assert response.status == 200
        return json.loads(response.read())


def test_dashboard_chromium_and_missing_fields(tmp_path, monkeypatch):
    reply = {"received_at": "2026-12-05T02:00:00+08:00", "indices": [
        {"label": "沪深300", "price": 4000.25, "change_pct": 1.25,
         "quote_time": "2026-12-04T16:00:00+08:00", "status": "EARLIER"},
        {"label": "恒生指数", "price": None, "change_pct": None, "status": "UNKNOWN"},
    ]}
    monkeypatch.setattr("v1_2.dashboard.market_overview", lambda: reply)
    html = tmp_path / "v1_1" / "dashboard.html"
    html.parent.mkdir()
    copyfile(ROOT / "v1_1/dashboard.html", html)
    output = tmp_path / "outputs" / "v1_1"
    run = output / "runs" / "current"
    pointer = {"run_id": "current", "summary_path": "runs/current/summary.json", "report_version": "1.2"}
    paths = {"backtests": "backtests/matrix.json", "shadow": "shadow/shadow-report.json",
             "risk": "risk/reference-risk.json"}
    dump(output / "latest.json", pointer)
    dump(run / "summary.json", pointer | {"status": "PARTIAL"} | {
        key: {"path": f"runs/current/{path}"} for key, path in paths.items()})
    dump(run / paths["backtests"], {"results": [{"symbol": "TEST-ETF", "metrics": {"total_return": .1}}]})
    dump(run / paths["shadow"], {"results": [{"symbol": "TEST-ETF", "stages": {"S1-B": {"status": "NOT_VERIFIED"}}}]})
    dump(run / paths["risk"], {"risk_xray": {"inputs": {"aligned_days": 90}},
         "lookthrough": {"disclosures": {"identified_equity_weight": "0.9953", "overlap": [
             {"funds": ["QQQM", "VOO"], "known_overlap": "0.5591", "as_of": ["2026-08-31", "2026-09-30"]},
             {"funds": ["VOO", "TEST-ETF"], "known_overlap": None},
         ]}}})
    dump(tmp_path / "outputs/v1_2/latest.json", {
        "run_id": "monitor-fixture", "report_version": "1.2", "rule_version": "V3.5",
        "latest_valid_quote_at": "2026-12-01T16:15:00+08:00", "results": {"TEST-ETF": None},
        "calendar": {"CN": {"status": "RENEWAL_DUE", "verified_through": "2026-12-31"}},
        "quote_health": "PASS", "minute_health": "PASS", "strategy_readiness": "PARTIAL",
        "s1_joint_funding": {"status": "REJECTED", "symbols": ["159915", "563360"],
                             "reasons": ["SHARED_STAGE_BUDGET"]},
        "daily_trend": {"TEST-ETF": {"session_date": "2026-12-01",
                                    "stages": {"S2": {"status": "CANDIDATE"}, "S4": {"status": "UNKNOWN"}}}},
        "decision_reviews": {"status": "PARTIAL", "as_of_date": "2026-12-02", "due": 1,
                             "overdue": 2, "upcoming": 3, "invalid": 1},
    })
    from v1_2.state import connect

    monitor_db = tmp_path / "monitor.sqlite3"
    with closing(connect(monitor_db)) as db, db:
        db.execute("INSERT INTO events (id,symbol,path,config_id,at,trigger,closed_at,close_reason) VALUES (?,?,?,?,?,?,?,?)",
                   ("sample", "159915", "S1-A", "fixture", "2026-12-01T02:00:00+00:00", "{}",
                    "2026-12-01T02:05:00+00:00", "STRUCTURE_INVALIDATED"))
    monkeypatch.setenv("VIBE_MONITOR_DB", str(monitor_db))
    with browser_page(tmp_path) as page:
        assert "尚未配置已确认的账户快照" in page.locator("#portfolio").inner_text()
        page.locator("#opportunities").get_by_text("尚未配置本地观察池", exact=True).wait_for()
        event = page.locator("#monitor-events").get_by_role("row").filter(has_text="159915")
        assert "STRUCTURE_INVALIDATED" in event.inner_text()
        forbidden = page.request.get(urljoin(page.url, "/api/monitor/events"))
        assert forbidden.status == 403

        market = page.locator("#market[data-ready=true]")
        market.wait_for()
        assert "4000.25" in market.get_by_role("row").filter(has_text="沪深300").inner_text()
        assert "+1.25%" in market.inner_text()
        assert "2026-12-04 16:00:00+08:00" in market.inner_text()
        assert "缺少有效行情" in market.get_by_role("row").filter(has_text="恒生指数").inner_text()
        page.set_viewport_size({"width": 390, "height": 844})
        geometry = market.locator(".table-scroll").evaluate(
            "node => [node.getBoundingClientRect().right, innerWidth, node.clientWidth, node.scrollWidth]"
        )
        assert 0 < geometry[0] <= geometry[1]
        assert 0 < geometry[2] < geometry[3]
        reply["indices"][1].update(price=21123.45, status="RECENT")
        with page.expect_response(lambda response: response.url.endswith("/api/market/overview")):
            page.get_by_role("button", name="刷新行情").click()
        market.get_by_text("21123.45", exact=True).wait_for()
        assert "current · 版本 1.2" in page.locator("#meta").inner_text()
        assert "monitor-fixture" in page.locator("#monitor").inner_text()
        assert "2026-12-01T16:15:00+08:00" in page.locator("#monitor").inner_text()
        assert "A 股交易日历待续期，已核验至 2026-12-31" in page.locator("#monitor").inner_text()
        assert "决定复查 2026-12-02 · 今日 1 · 逾期 2 · 待到期 3 · 归档未核验 1" in page.locator("#monitor").inner_text()
        assert "报价 PASS · 分钟线 PASS · 策略证据 PARTIAL" in page.locator("#monitor").inner_text()
        assert "S1 资金联审 159915 / 563360 · 待分配复核" in page.locator("#monitor").inner_text()
        assert "收盘诊断" in page.locator("#monitor").inner_text()
        assert "CANDIDATE" in page.locator("#monitor").inner_text()
        comparison = page.locator("#etf-comparison[data-ready=true]")
        fund = comparison.get_by_role("row").filter(has_text="520500").filter(has_text="2026-09-30")
        assert "16.83%" in fund.inner_text() and "+0.18 个百分点" in fund.inner_text()
        comparison.get_by_text("原始披露").click()
        assert comparison.get_by_role("link", name="收益报告").last.get_attribute("href").endswith("#page=4")
        close_row = comparison.get_by_role("row").filter(has_text="520500").filter(has_text="2026-12-04")
        assert "1.281 / 1.2889" in close_row.inner_text()
        assert "8.60" in close_row.inner_text()
        a500_close = comparison.get_by_role("row").filter(has_text="563360").filter(has_text="2026-12-04")
        assert "0.19%（62 个收益观测）" in a500_close.inner_text()
        assert "0.82%（58 个收益观测）" in close_row.inner_text()
        assert "10.00% / UNKNOWN" in page.locator("#backtests").inner_text()
        assert "NOT_VERIFIED" in page.locator("#shadow").inner_text()
        assert "S1-A" in page.locator("#shadow").inner_text()
        assert "S1-B" in page.locator("#shadow").inner_text()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
        shadow_details = page.get_by_role("region", name="阶段诊断明细")
        assert shadow_details.evaluate("(el) => el.scrollWidth > el.clientWidth")
        shadow_details.evaluate("(el) => { el.scrollLeft = el.scrollWidth; }")
        assert shadow_details.evaluate("(el) => el.scrollLeft > 0")
        assert "90" in page.locator("#risk").inner_text()
        assert "99.53%" in page.locator("#risk").inner_text()
        assert "披露重叠下限 55.91% · 持仓日期 2026-08-31 / 2026-09-30" in page.locator("#risk").inner_text()
        assert "UNKNOWN" in page.locator("#risk").inner_text()


def test_dashboard_portfolio_requires_local_request_and_shows_reconciled_totals(tmp_path, monkeypatch):
    from v1_2.tests.test_exposure import form

    monkeypatch.setattr("v1_2.dashboard.market_overview", lambda: {"indices": []})
    html = tmp_path / "v1_1/dashboard.html"
    html.parent.mkdir()
    copyfile(ROOT / "v1_1/dashboard.html", html)
    # The isolated dashboard expects its regular research and monitor routes.
    dump(tmp_path / "outputs/v1_1/latest.json", {})
    dump(tmp_path / "outputs/v1_2/latest.json", {})
    observed = datetime(2026, 12, 5, 2, tzinfo=CN)
    monkeypatch.setattr("v1_2.dashboard.datetime", type("DashboardClock", (datetime,), {
        "now": staticmethod(lambda tz: observed.astimezone(tz)),
    }))
    midnight = observed.replace(hour=0, minute=0, second=0, microsecond=0)
    opening_at = midnight.isoformat()
    prior_trade = (midnight - timedelta(days=1)).isoformat()
    at, day = observed.isoformat(), observed.date().isoformat()
    view, snapshot, ledger, point = [tmp_path / f"{name}.json"
                                    for name in ("view", "snapshot", "ledger", "point")]
    record = {"as_of": at, "source_ref": "synthetic-private-source"}
    dump(view, {"today": day, "method": "average", "issues": [], "legacy": [],
                "holdings": [{"symbol": "VOO", "shares": 2}],
                "trades": [{"id": "test-trade", "date": prior_trade[:10], "created_at": prior_trade, "type": "buy",
                            "symbol": "VOO", "account": "券商样本", "shares": 2}]})
    dump(snapshot, {"version": 1, "accounts": {
        "券商样本": {**record, "long_only": True, "positions": {"VOO": 2},
                 "cash": {"CNY": {"total": 3000, "available": 3000}}},
        "银行样本": {**record, "long_only": True, "positions": {},
                 "cash": {"USD": {"total": 100, "available": 100}}},
    }, "marks": {"VOO": {**record, "price": 400, "currency": "USD"}},
        "fx_cny_per_unit": {"USD": {**record, "rate": 7}}})
    confirmed = {"confirmed": True, "confirmed_at": at, "currency": "CNY",
                 "global_book_complete": True, "leverage": False,
                 "account_scope": {"券商样本": "broker", "银行样本": "bank"}, "positions": {"VOO": 2},
                 "upstream_holdings_sha256": sha256(view.read_bytes()).hexdigest(),
                 "account_snapshot_sha256": sha256(snapshot.read_bytes()).hexdigest()}
    dump(ledger, confirmed)
    dump(point, {"at": at, "holdings_view": view.name, "accounts_snapshot": snapshot.name, "ledger": ledger.name})
    opening = tmp_path / "opening.json"
    opening_ledger = tmp_path / "ledger-open.json"
    opening_snapshot = json.loads(snapshot.read_bytes())
    for group in ("accounts", "marks", "fx_cny_per_unit"):
        for item in opening_snapshot[group].values():
            item["as_of"] = opening_at
    opening_snapshot["accounts"]["券商样本"]["cash"]["CNY"] = {"total": 2500, "available": 2500}
    opening_snapshot["marks"]["VOO"]["price"] = 380
    dump(opening, opening_snapshot)
    dump(opening_ledger, confirmed | {"account_snapshot_sha256": sha256(opening.read_bytes()).hexdigest()})
    journal = tmp_path / "cash.csv"
    fields = ["id", "at", "account", "currency", "kind", "amount", "pair", "source_ref",
              "fx_cny_per_unit", "fx_as_of", "fx_source_ref"]
    with journal.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(fields)
        writer.writerow(["deposit", at, "券商样本", "CNY", "deposit", 500, "", "synthetic-flow", "", "", ""])
    manifest = tmp_path / "manifest.json"
    dump(manifest, {"version": 1, "journal_confirmed": True, "cash_journal": journal.name,
                    "cash_journal_sha256": sha256(journal.read_bytes()).hexdigest(),
                    "checkpoints": [{"at": opening_at, "holdings_view": view.name,
                                     "accounts_snapshot": opening.name, "ledger": opening_ledger.name},
                                    json.loads(point.read_bytes())]})
    disclosures = tmp_path / "disclosures"
    disclosures.mkdir()
    filing = disclosures / "VOO.txt"
    filing.write_bytes(form())
    risk_policy = tmp_path / "risk-policy.json"
    dump(risk_policy, {"version": 1,
                       "limits": {"min_cash_weight": ".40", "max_issuer_weight": ".45", "max_drawdown": ".20"},
                       "scenarios": {"股票下跌": {"equity": "-.20"}, "美元变动": {"fx": {"USD": "-.10"}}}})
    with browser_page(tmp_path, portfolio_checkpoint=point, performance_manifest=manifest,
                      portfolio_disclosures=disclosures, portfolio_risk_policy=risk_policy) as page:
        portfolio = page.locator("#portfolio")
        assert "9,300.00" in portfolio.inner_text()
        assert "39.78%" in portfolio.inner_text()
        assert "USD 67.74%" in portfolio.inner_text()
        assert "8,600.00" in portfolio.get_by_role("row").filter(has_text="券商样本").inner_text()
        assert "700.00" in portfolio.get_by_role("row").filter(has_text="银行样本").inner_text()
        for label in ("今日收益", "累计收益"):
            assert "280.00" in portfolio.locator("div").filter(has=page.get_by_text(label, exact=True)).inner_text()
        assert "3.29%" in portfolio.inner_text()
        portfolio.get_by_text("持仓风险", exact=True).click()
        risk = portfolio.locator(".asset-risk")
        assert "已识别发行人 39.14%" in risk.inner_text()
        assert "未归属 21.08%" in risk.inner_text()
        assert "2026-11-27" in risk.inner_text()
        assert risk.get_by_role("link", name="VOO", exact=True).get_attribute("href").startswith("https://www.sec.gov/")
        assert "39.14%" in risk.get_by_role("row").filter(has_text="Alphabet Inc").inner_text()
        assert "超限" in risk.get_by_role("row").filter(has_text="最低现金占比").inner_text()
        assert "待核验" in risk.get_by_role("row").filter(has_text="发行人占比上限").inner_text()
        assert "通过" in risk.get_by_role("row").filter(has_text="历史回撤上限").inner_text()
        assert "-12.04% 至 -7.83%" in risk.get_by_role("row").filter(has_text="股票下跌").inner_text()
        assert "-6.77%" in risk.get_by_role("row").filter(has_text="美元变动").inner_text()

        filing.write_bytes(b"malformed filing")
        page.reload()
        portfolio.get_by_text("持仓风险", exact=True).click()
        assert "披露无法校验" in risk.inner_text()
        assert "未归属 60.22%" in risk.inner_text()
        assert "9,300.00" in portfolio.inner_text()
        filing.write_bytes(form())
        previous_day = portfolio_summary(point, observed + timedelta(days=1), performance_manifest=manifest)
        assert previous_day["performance"]["gain_cny"] == 280
        assert previous_day["performance"]["today_gain_cny"] is None
        url = "/api/portfolio/summary"
        port = urlsplit(page.url).port
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            for headers in ({}, {"Host": f"external.example:{port}", "X-Vibe-Local-View": "portfolio"},
                            {"Sec-Fetch-Site": "cross-site", "X-Vibe-Local-View": "portfolio"}):
                client.request("GET", url, headers=headers)
                response = client.getresponse()
                assert response.status == 403
                assert json.loads(response.read()) == {"status": "FORBIDDEN"}
            client.request("GET", url, headers={"X-Vibe-Local-View": "portfolio"})
            response = client.getresponse()
            assert response.status == 200
            assert response.getheader("Cache-Control") == "no-store"
            body = response.read().decode()
            assert "synthetic-private-source" not in body
            assert str(tmp_path) not in body
            assert "cash_journal_sha256" not in body

        # Equal NAV and date still require the exact same closing confirmation.
        different_ledger = tmp_path / "different.json"
        different_ledger.write_bytes(ledger.read_bytes() + b"\n")
        different_history = json.loads(manifest.read_bytes())
        different_history["checkpoints"][-1]["ledger"] = different_ledger.name
        dump(manifest, different_history)
        page.reload()
        portfolio.get_by_text("收益历史末点与资产快照不一致", exact=True).wait_for()
        assert "9,300.00" in portfolio.inner_text()

        # A deposit between valuations should keep the amount and label the return approximate.
        midpoint = (midnight + (observed - midnight) / 2).isoformat()
        journal.write_text(journal.read_text().replace(at, midpoint))
        corrected_history = json.loads(manifest.read_bytes())
        corrected_history["checkpoints"][-1]["ledger"] = ledger.name
        corrected_history["cash_journal_sha256"] = sha256(journal.read_bytes()).hexdigest()
        dump(manifest, corrected_history)
        page.reload()
        portfolio.get_by_text("累计收益率（近似）", exact=True).wait_for()
        assert "280.00" in portfolio.inner_text()
        portfolio.get_by_text("持仓风险", exact=True).click()
        assert "待核验" in risk.get_by_role("row").filter(has_text="历史回撤上限").inner_text()
        risk_policy.write_text("invalid configuration", encoding="utf-8")
        page.reload()
        portfolio.get_by_text("持仓风险", exact=True).click()
        risk.get_by_text("风险政策无法读取或校验", exact=True).wait_for()
        assert "9,300.00" in portfolio.inner_text()
        journal.write_bytes(journal.read_bytes() + b"\n")
        page.reload()
        portfolio.get_by_text("收益历史未通过现金流水对账", exact=True).wait_for()
        assert "9,300.00" in portfolio.inner_text()

        # A changed snapshot can never leave the old totals on a new page load.
        snapshot.write_bytes(snapshot.read_bytes() + b"\n")
        page.reload()
        portfolio.get_by_text("账户快照未通过对账", exact=True).wait_for()


def test_upstream_watch_to_dashboard_opportunities(tmp_path, monkeypatch, upstream_api):
    from v1_2.research_snapshot import build_snapshot, write_snapshot
    from v1_2.tests.test_research import batch, CAPTURED

    port, token_file = upstream_api
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
        for symbol in ("VOO", "QQQM"):
            client.request("POST", "/ledger/watch", json.dumps({"symbol": symbol, "note": "隔离自选记录"}),
                           {"Authorization": "Bearer " + token_file.read_text().strip(),
                            "Content-Type": "application/json"})
            response = client.getresponse()
            assert 200 <= response.status < 300
            response.read()
    path = tmp_path / ".private/opportunities.json"
    cmd = [sys.executable, "-m", "v1_2.opportunities", str(path),
           "--import-watch", str(token_file), "--port", str(port)]
    imported = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=True, timeout=20)
    assert json.loads(imported.stdout) == {"status": "IMPORTED", "entries": 2}
    raw = path.read_bytes()
    repeat = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert repeat.returncode == 1 and path.read_bytes() == raw
    records = json.loads(raw)
    assert all(row["classification"] == "INSUFFICIENT_DATA" and row["source_refs"][0].startswith("upstream-ledger:watch:")
               for row in records["items"])
    voo = next(row for row in records["items"] if row["symbol"] == "VOO")
    voo.update(classification="RESEARCH", priority=1, basis="模拟机会依据", thesis="模拟可检验假设",
               counterevidence="模拟反证", next_task="核对披露", entry_condition="通过研究复核",
               exit_condition="假设失效")
    archive = tmp_path / "research"
    manifest, report, evidence = batch()
    manifest.update(symbol="VOO", market="US")
    saved = write_snapshot(build_snapshot(manifest, report, evidence, captured_at=CAPTURED), archive)
    voo["research_sha256"] = saved.stem
    qqqm = next(row for row in records["items"] if row["symbol"] == "QQQM")
    qqqm["research_sha256"] = saved.stem
    records["items"].append({**voo, "symbol": "NVDA", "counterevidence": ""})
    dump(path, records)
    html = tmp_path / "v1_1/dashboard.html"
    html.parent.mkdir()
    copyfile(ROOT / "v1_1/dashboard.html", html)
    dump(tmp_path / "outputs/v1_1/latest.json", {})
    dump(tmp_path / "outputs/v1_2/latest.json", {})
    monkeypatch.setattr("v1_2.dashboard.market_overview", lambda: {"indices": []})
    with browser_page(tmp_path, opportunity_pool=path, opportunity_research_archive=archive) as page:
        panel = page.locator("#opportunities")
        panel.get_by_text("有 1 条记录待核验", exact=True).wait_for()
        panel.get_by_text("有 1 个研究引用待核验", exact=True).wait_for()
        selection = panel.get_by_label("分类")
        selection.select_option("RESEARCH")
        assert panel.locator("summary").count() == 1
        panel.get_by_text("VOO · 值得深入研究 · 优先级 1", exact=True).click()
        assert "模拟反证" in panel.inner_text() and "假设失效" in panel.inner_text()
        assert "已归档，仍有研究缺口" in panel.inner_text()
        assert "1 / 2" in panel.inner_text()
        assert "synthetic report content" not in panel.inner_text()
        selection.select_option("INSUFFICIENT_DATA")
        assert "QQQM" in panel.locator("summary").inner_text()
        assert "NVDA" not in panel.inner_text()
        response = page.request.get(urljoin(page.url, "/api/opportunities"))
        assert response.status == 403
        saved.write_bytes(saved.read_bytes() + b" ")
        page.reload()
        panel.get_by_text("有 2 个研究引用待核验", exact=True).wait_for()


def test_read_only_monitor_api(tmp_path):
    now = datetime.now(timezone.utc).isoformat()
    dump(tmp_path / "outputs/v1_2/latest.json", {
        "at": now, "heartbeat_max_age_seconds": "invalid", "run_id": "monitor-fixture",
        "report_version": "1.2", "rule_version": "V3.5", "mode": "shadow",
        "latest_valid_quote_at": "2026-12-04T15:00:00+08:00", "status": "PASS",
        "results": {"159915": {"status": "UNKNOWN", "stages": {"S1-A": {"status": "UNKNOWN"}, "S1-B": ["invalid"]}}},
        "daily_trend": {"159915": {"stages": {"S2": {"status": "NO_SIGNAL"}}}},
    })
    with server(0, tmp_path, tmp_path / "missing.sqlite3") as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            status = get_json(http, "/api/monitor/status")
            signals = get_json(http, "/api/monitor/signals")
            alerts = get_json(http, "/api/monitor/alerts")
            reviews = get_json(http, "/api/monitor/reviews")
            risk = get_json(http, "/api/reference-risk")
        finally:
            http.shutdown()
            thread.join()
    assert status["health_status"] == "PASS"
    assert status["rule_version"] == "V3.5"
    assert signals["signals"] == [{"symbol": "159915", "status": "UNKNOWN", "s1_a": "UNKNOWN",
                                    "s1_b": "UNKNOWN", "s2": "NO_SIGNAL", "s3": "UNKNOWN",
                                    "s4": "UNKNOWN"}]
    assert alerts == {"status": "NOT_CONFIGURED", "alerts": []}
    assert reviews == {"status": "NOT_CONFIGURED", "available": False}
    assert risk == {"status": "NOT_CONFIGURED", "available": False}


def test_read_only_api_exposes_public_risk_and_review_summary(tmp_path):
    run = tmp_path / "outputs/v1_1/runs/run-1"
    dump(tmp_path / "outputs/v1_1/latest.json", {
        "run_id": "run-1", "summary_path": "runs/run-1/summary.json",
    })
    dump(run / "summary.json", {"risk": {"path": "runs/run-1/risk/reference-risk.json"}})
    dump(run / "risk/reference-risk.json", {
        "status": "PARTIAL", "generated_at": "2026-12-04T00:00:00+00:00",
        "direct_risk_status": "PASS", "gaps": ["UNCLASSIFIED_WEIGHT"],
        "risk_xray": {"inputs": {"aligned_days": 90}, "concentration": {"hhi": "0.2", "effective_n": "5"},
                      "volatility": {"annualized_vol": "0.3"}, "drawdown": {"max_drawdown": "-0.1"}},
        "lookthrough": {"disclosures": {"identified_equity_weight": "0.8", "overlap": [
            {"funds": ["VOO", "QQQM"], "known_overlap": "0.5", "as_of": ["2026-08-31", "2026-09-30"]}
        ]}},
    })
    dump(tmp_path / "outputs/v1_2/latest.json", {"decision_reviews": {
        "status": "PARTIAL", "as_of_date": "2026-12-04", "due": 1, "overdue": 2,
        "upcoming": 3, "invalid": 4,
    }})
    with server(0, tmp_path, tmp_path / "missing.sqlite3") as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            reviews = get_json(http, "/api/monitor/reviews")
            risk = get_json(http, "/api/reference-risk")
        finally:
            http.shutdown()
            thread.join()
    assert reviews["status"] == "PARTIAL"
    assert reviews["overdue"] == 2
    assert risk["status"] == "PARTIAL"
    assert risk["risk_xray"]["aligned_days"] == 90
    assert risk["lookthrough"]["overlap"][0]["funds"] == ["VOO", "QQQM"]


@pytest.mark.skipif(not os.getenv("VIBE_BROWSER_REAL_REPORTS"), reason="requires local real report files")
def test_dashboard_chromium_real_latest_pointers():
    pointer = json.loads((ROOT / "outputs/v1_1/latest.json").read_text())
    latest = json.loads((ROOT / "outputs/v1_2/latest.json").read_text())
    audit = json.loads((ROOT / "outputs/v1_1" / pointer["summary_path"]).read_text())
    risk = json.loads((ROOT / "outputs/v1_1" / audit["risk"]["path"]).read_text())
    with browser_page(ROOT) as page:
        market = page.locator("#market[data-ready=true]")
        market.wait_for()
        assert market.get_by_role("row").count() == 7
        assert market.get_by_text("缺少有效行情").count() < 6
        assert pointer["run_id"] in page.locator("#meta").inner_text()
        assert latest["run_id"] in page.locator("#monitor").inner_text()
        assert latest["latest_valid_quote_at"] in page.locator("#monitor").inner_text()
        assert page.locator("#monitor table:first-of-type tbody tr").count() == 7
        assert page.locator("#backtests tbody tr").count() > 0
        assert page.locator("#shadow tbody tr").count() > 0
        assert page.locator("#risk tbody tr").count() > 0
        if risk.get("lookthrough", {}).get("disclosures"):
            assert "已识别公司敞口" in page.locator("#risk").inner_text()
            assert "QQQM / VOO" in page.locator("#risk").inner_text()
        assert "S1-A" in page.locator("#shadow").inner_text()
        assert "S1-B" in page.locator("#shadow").inner_text()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
        shadow_details = page.get_by_role("region", name="阶段诊断明细")
        assert shadow_details.evaluate("(el) => el.scrollWidth > el.clientWidth")
        shadow_details.evaluate("(el) => { el.scrollLeft = el.scrollWidth; }")
        assert shadow_details.evaluate("(el) => el.scrollLeft > 0")
