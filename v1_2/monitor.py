"""Background V1.2 monitor. No browser or trading API dependency."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, time, timedelta, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

from .calendar import CN, HK, coverage, latest_complete_end, phase, previous_trading_day, sessions
from .daily_trend import apply_hsidi_close, evaluate_daily_trend
from .disclosures import disclosure_market, refresh_disclosures
from .market import (Quote, complete_bars, eastmoney_bars, eastmoney_quote, final_daily_bar,
                     quote_quality, tencent_bars, tencent_quotes)
from .hk_breadth import fetch_close_breadth, fetch_live_members, fetch_live_roster, live_breadth
from .hk_sources import fetch_hk_context
from .iopv import fetch_iopv_snapshot, iopv_observation
from .review_agenda import scan_archive, sync_local_events
from .state import connect, drain, encode, queue, read_summary, send
from .strategy import DEFAULT_CONFIG, evaluate, funding_group, load_config

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "work" / "v1_2" / "monitor.sqlite3"
REPORT = ROOT / "outputs" / "v1_2" / "latest.json"
LOG = logging.getLogger("vibe-monitor")


def market_state(now):
    try:
        current = phase(now)
    except ValueError:
        return "CALENDAR_NOT_VERIFIED"
    if current == "IN_SESSION" and now.astimezone(CN).time() >= time(14, 57):
        return "CLOSING_AUCTION"
    return current


def health_snapshot(report, now, max_age_seconds):
    if not report:
        return {"health_status": "UNKNOWN", "heartbeat_age_seconds": None,
                "heartbeat_max_age_seconds": max_age_seconds}
    try:
        observed = datetime.fromisoformat(report["at"])
        age = (now - observed).total_seconds()
    except (KeyError, TypeError, ValueError):
        return {"health_status": "UNKNOWN", "heartbeat_age_seconds": None,
                "heartbeat_max_age_seconds": max_age_seconds}
    if age < 0 or age > max_age_seconds:
        status = "STALE"
    elif report.get("status") == "CALENDAR_NOT_VERIFIED":
        status = "UNKNOWN"
    elif report.get("status") == "DEGRADED" or report.get("data_health") == "DEGRADED":
        status = "DEGRADED"
    else:
        status = "PASS"
    return {"health_status": status, "heartbeat_age_seconds": age,
            "heartbeat_max_age_seconds": max_age_seconds}


class Monitor:
    def __init__(self, config, db_path, ledger, report, holdings_view=None, accounts_snapshot=None,
                 decision_archive=None, announcement_symbol=None, *, announcement_symbols=()):
        self.config = config
        self.params = config["engineering_assumptions"]
        self.universe = config["universe"]
        self.db_path, self.ledger, self.report = db_path, ledger, Path(report)
        self.config_id = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
        self.backoff = {}
        self.completed_windows = {}
        self.hk_roster = None
        self.stock_api = os.getenv("VIBE_STOCK_API_BIN")
        self.holdings_view = holdings_view
        self.accounts_snapshot = accounts_snapshot
        self.decision_archive = decision_archive
        selected = (*announcement_symbols, announcement_symbol) if announcement_symbol else announcement_symbols
        self.announcement_symbols = tuple(dict.fromkeys(selected))

    def source(self, scope, name, fn, validate, attempts):
        key = scope, name
        count, next_try = self.backoff.get(key, (0, 0))
        started = datetime.now(timezone.utc).isoformat()
        entry = {"scope": scope, "source": name, "at": started, "raw": None}
        attempts.append(entry)
        if monotonic() < next_try:
            entry.update(status="SKIPPED", reason="BACKOFF")
            return None
        try:
            value, raw = fn(lambda body: entry.update(raw=body))
            entry["raw"] = raw
            value = validate(value)
        except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, subprocess.SubprocessError) as exc:
            self.backoff[key] = count + 1, monotonic() + min(300, 5 * 2 ** min(count, 6))
            entry.update(status="FAIL", reason=f"{type(exc).__name__}: {str(exc)[:180]}")
            return None
        self.backoff.pop(key, None)
        entry.update(status="PASS", reason=None)
        return value

    def stock_supplement(self, symbol, capture):
        proc = subprocess.run([self.stock_api, "get-stock", symbol.upper(), "--source", "sina"],
                              timeout=5, capture_output=True, text=True)
        capture(proc.stdout)
        if proc.returncode:
            raise ValueError(f"stock-api exited {proc.returncode}")
        payload = json.loads(proc.stdout)
        if payload.get("code") != symbol.upper():
            raise ValueError("stock-api symbol mismatch")
        # The tested CLI payload does not carry market quote time or executable book.
        raise ValueError("supplemental quote has no verified timestamp/book")

    def quotes(self, symbols, mode, attempts):
        def packet(fetch):
            (quotes, raw) = tencent_quotes(symbols, fetch)
            if not quotes:
                raise ValueError("empty Tencent response")
            return quotes, raw

        packet_result = self.source("quote:batch", "tencent", packet, lambda value: value, attempts) or {}

        def one(symbol):
            limit = not symbol.startswith(("sh000", "sz399"))
            def validate(value):
                if not isinstance(value, Quote):
                    raise ValueError(value or "MISSING_SECURITY")
                received_at = datetime.now(timezone.utc)
                checked = quote_quality(value, symbol, received_at,
                                        self.params["quote_max_age_seconds"], mode, limit,
                                        received_at=received_at)
                if checked["status"] != "PASS":
                    raise ValueError(",".join(checked["errors"]))
                return value, checked

            local = []
            quote = packet_result.get(symbol)
            try:
                result = validate(quote)
                local.append({"scope": symbol, "source": "tencent", "at": result[1]["received_at"],
                              "status": "PASS", "reason": None, "raw": None})
                return result, "tencent", local
            except ValueError as exc:
                local.append({"scope": symbol, "source": "tencent", "at": datetime.now(timezone.utc).isoformat(),
                              "status": "FAIL", "reason": str(exc), "raw": None})
            result = self.source(symbol, "eastmoney", lambda save: eastmoney_quote(symbol, save), validate, local)
            if result is None and self.stock_api:
                self.source(symbol, "stock-api/sina", lambda save: self.stock_supplement(symbol, save),
                            lambda value: value, local)
            return result, "eastmoney" if result else None, local

        output = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for symbol, (result, source, local) in zip(symbols, pool.map(one, symbols)):
                attempts.extend(local)
                if result:
                    quote, quality = result
                    output[symbol] = {"quote": quote, "quality": quality, "source": source}
        return output

    def bars(self, symbol, cutoff, attempts, closing=None, *, include_history=False):
        period = 101 if closing else 5
        day = cutoff.astimezone(CN).date()
        prior = (day - timedelta(days=150) if include_history else day) if closing else previous_trading_day(day)

        def validate(rows):
            if closing:
                result = final_daily_bar(rows, cutoff, closing)
                if not result:
                    raise ValueError("bar confirmation missing")
                return (result, rows) if include_history else result
            current = complete_bars(rows, cutoff)
            prior_bars = complete_bars(rows, datetime.combine(prior, time(15), CN))
            return current, prior_bars

        scope = f"{symbol}:{period}"
        for source, call in (
            ("eastmoney", lambda save: eastmoney_bars(symbol, prior, day, period, save)),
            ("tencent", lambda save: tencent_bars(symbol, period, save, daily_count=100)
             if include_history else tencent_bars(symbol, period, save)),
        ):
            result = self.source(scope, source, call, validate, attempts)
            if result:
                return result, source
        return None, None

    def collect_hk(self, cutoff, previous, attempts):
        max_age = self.params["quote_max_age_seconds"]
        def clock():
            return datetime.now(timezone.utc)

        now = clock()
        day = now.astimezone(HK).date()
        if coverage(day, "HK")["status"] == "NOT_VERIFIED":
            return {"session": None}, None, None
        context, source_attempts = fetch_hk_context(now, max_age, clock)
        attempts.extend(source_attempts)
        if context["session"] != "IN_SESSION" or not any(
            spec.get("hk_index") == "HSIDI" for spec in self.universe.values()
        ):
            return context, None, None
        iopv = None
        if "520500" in self.universe:
            snapshot = self.source("cn:520500_iopv", "eastmoney", fetch_iopv_snapshot, lambda value: value, attempts)
            iopv = (iopv_observation(snapshot, clock(), max_age) if snapshot is not None
                    else {"status": "UNKNOWN", "reason": attempts[-1]["reason"]})
        try:
            prior = previous_trading_day(day, "HK")
        except ValueError:
            return context, {"status": "UNKNOWN", "reason": "HK_ROSTER_DATE_NOT_VERIFIED"}, iopv
        if self.hk_roster is None or self.hk_roster["date"] != prior.isoformat():
            self.hk_roster = self.source("hk:hsidi_live_roster", "hsi-official",
                                         lambda capture: fetch_live_roster(prior, capture), lambda value: value,
                                         attempts)
        if self.hk_roster is None:
            return context, {"status": "UNKNOWN", "reason": attempts[-1]["reason"]}, iopv
        earlier = previous.get("hk_live_breadth", {}) if previous.get("config_sha256") == self.config_id else {}
        breadth = self.source("hk:hsidi_live_quotes", "tencent",
                              lambda capture: fetch_live_members(self.hk_roster, capture),
                              lambda quotes: live_breadth(quotes, self.hk_roster, cutoff, clock(), max_age, earlier),
                              attempts)
        if breadth is None:
            return context, {"status": "UNKNOWN", "reason": attempts[-1]["reason"]}, iopv
        context["breadth"] = breadth
        return context, breadth, iopv

    def acquire(self, end):
        now = datetime.now(timezone.utc)
        with closing(connect(self.db_path)) as db:
            previous = read_summary(self.db_path)
            status = market_state(now)
            day = now.astimezone(CN).date()
            postclose = status == "CLOSED" and bool(sessions(day))
            # Recheck the close when daily confirmation was incomplete.
            check_close = postclose and (end or previous.get("session_date") != str(day)
                                     or not previous.get("daily_confirmed"))
            candidates = {code: spec["exchange"] + code for code, spec in self.universe.items()}
            symbols = set(candidates.values())
            if status == "IN_SESSION" or check_close:
                symbols.update(peer for spec in self.universe.values() for peer in spec.get("peers", []))
            attempts = []
            quotes = self.quotes(sorted(symbols), "close" if check_close else "live", attempts) if (
                status == "IN_SESSION" or check_close) else {}
            stamp = datetime.now(timezone.utc)
            cutoff = latest_complete_end(now, self.params["bar_confirmation_seconds"]) if status == "IN_SESSION" else None
            if cutoff and not any(start <= cutoff.time() <= finish and start <= now.astimezone(CN).time() < finish
                                  for start, finish in sessions(day)):
                cutoff = None
            rid = uuid4().hex
            results = {}
            daily = dict(previous.get("daily", {})) if previous.get("session_date") == str(day) else {}
            daily_trend = previous.get("daily_trend", {})
            if check_close:
                daily_trend = self.closed_trends(candidates, quotes, daily, stamp, rid, attempts)
            intraday = {}
            completed_windows = {}
            if cutoff:
                fresh = []
                for code, key in candidates.items():
                    if self.universe[code]["role"] == "watch":
                        continue
                    cached = self.completed_windows.get(key)
                    if cached and cached[0] == cutoff:
                        _, bars, source, source_round = cached
                        completed_windows[key] = cached
                        intraday[key] = bars, source, source_round
                        attempts.append({"scope": f"{key}:5", "source": source, "at": stamp.isoformat(),
                                         "status": "REUSED", "reason": "SAME_COMPLETE_WINDOW", "raw": None,
                                         "source_round_id": source_round})
                    else:
                        fresh.append(key)

                def collect(key):
                    local_attempts = []
                    result = self.bars(key, cutoff, local_attempts)
                    return result, local_attempts

                if fresh:
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        for key, ((bars, source), local_attempts) in zip(fresh, pool.map(collect, fresh)):
                            source_round = rid if bars else None
                            intraday[key] = bars, source, source_round
                            if bars:
                                completed_windows[key] = cutoff, bars, source, source_round
                            attempts.extend(local_attempts)

            hk_context = hk_live = hk_iopv = None
            if cutoff and any(spec.get("hk_evidence_required") and spec["role"] != "watch"
                              for spec in self.universe.values()):
                hk_context, hk_live, hk_iopv = self.collect_hk(cutoff, previous, attempts)

            stamp = datetime.now(timezone.utc)
            final_day = stamp.astimezone(CN).date()
            final_phase = market_state(stamp)
            transition = None
            if final_phase != status or final_day != day:
                transition = {"from": status, "to": final_phase}
                status = final_phase
                if final_day != day:
                    daily = {}
                    day = final_day
                # Keep raw attempts for audit but stop using evidence acquired
                # under a prior phase. The following round restarts acquisition.
                quotes = {}
                check_close = False
                cutoff = None
                intraday = {}
                completed_windows = {}
                hk_context = hk_live = hk_iopv = None
            if status == "IN_SESSION":
                for key, packet in list(quotes.items()):
                    valid = quote_quality(packet["quote"], key, stamp, self.params["quote_max_age_seconds"],
                                          require_limit=not key.startswith(("sh000", "sz399")))
                    if valid["status"] != "PASS":
                        quotes.pop(key)
                        attempts.append({"scope": key, "source": packet["source"], "at": stamp.isoformat(),
                                         "status": "EXPIRED", "reason": ",".join(valid["errors"]), "raw": None})

            for code, key in candidates.items():
                spec = self.universe[code]
                packet = quotes.get(key, {})
                record = {"quote_time": packet.get("quality", {}).get("quote_time"),
                          "quote_quality": packet.get("quality"),
                          "source": packet.get("source"), "status": "PASS" if packet else "UNKNOWN"}
                results[code] = record
                if spec["role"] == "watch":
                    continue
                quote = packet.get("quote")
                if status != "CALENDAR_NOT_VERIFIED":
                    self.invalidate(db, code, quote, stamp)
                if status != "IN_SESSION":
                    record["stages"] = self.unknown(status)
                    continue
                if not cutoff:
                    record["stages"] = self.unknown("MARKET_PHASE_CHANGED" if transition else "COMPLETE_BAR_REQUIRED")
                    continue
                bar_end = cutoff.isoformat()
                bar_pair, source, source_round = intraday[key]
                bars, prior_bars = bar_pair or ([], [])
                peers = {}
                for peer in spec.get("peers", []):
                    peer_quote = quotes.get(peer, {}).get("quote")
                    peers[peer] = (peer_quote.change_pct if peer_quote and quote and peer_quote.at >= cutoff
                                   and abs((peer_quote.at - quote.at).total_seconds()) <= self.params["poll_seconds"]
                                   else None)
                evaluated_at = stamp
                quote_gate = quote is not None and quote.at >= cutoff
                hk = hk_context if spec.get("hk_evidence_required") else None
                stages = evaluate(code, bars or [], quote, "PASS" if quote_gate else "UNKNOWN",
                                  peers, self.config, evaluated_at, self.ledger, hk, prior_bars, self.holdings_view,
                                  self.accounts_snapshot)
                reentry = self.structural_reentry_waits(db, code, cutoff)
                for path, stage in stages.items():
                    if path in reentry:
                        stage["reentry"] = reentry[path]
                        if stage["status"] == "TECHNICAL_TRIGGER":
                            stage["status"] = "REENTRY_WAIT"
                            stage["buy_permission"] = "WITHHELD"
                    stage["evidence"] = {"round_id": rid, "rule_version": self.config["rule_version"],
                                         "implementation_version": self.config["implementation_version"], "quote": asdict(quote) if quote else None,
                                         "quote_quality": packet.get("quality"),
                                         "bar_source": source, "bar_end": bar_end, "bar_round_id": source_round,
                                         "quote_source": packet.get("source")}
                record["stages"], record["bar_end"] = stages, bar_end
            joint_funding = self.review_joint_funding(db, results, stamp) if cutoff else None
            for code, record in results.items():
                if "bar_end" not in record:
                    continue
                stages = record["stages"]
                for path, stage in stages.items():
                    if stage["status"] == "TECHNICAL_TRIGGER":
                        self.trigger(db, code, path, cutoff, stamp, stage)
                db.execute("INSERT INTO evaluations VALUES (?,?,?,?) ON CONFLICT DO UPDATE SET result=excluded.result",
                           (code, record["bar_end"], self.config_id, encode(stages)))
            valid_times = [row["quote_time"] for row in results.values() if row["quote_time"]]
            if previous.get("latest_valid_quote_at"):
                valid_times.append(previous["latest_valid_quote_at"])
            last_valid = max(valid_times, default=None)
            quote_health = "NOT_CHECKED"
            if not transition and (status == "IN_SESSION" or check_close):
                quote_health = "PASS" if all(key in quotes for key in symbols) else "DEGRADED"
            minute_health = "NOT_CHECKED"
            strategy_readiness = "NOT_EVALUATED"
            if intraday:
                minute_health = "PASS" if all(bars for bars, _, _ in intraday.values()) else "DEGRADED"
                strategy_readiness = ("PARTIAL" if any(stage["status"] == "UNKNOWN"
                    for row in results.values() for stage in row.get("stages", {}).values()) else "READY")
            data_health = previous.get("data_health", "NOT_CHECKED")
            if quote_health != "NOT_CHECKED":
                data_health = "DEGRADED" if "DEGRADED" in {quote_health, minute_health} else "PASS"
            monitor_status = ("DEGRADED" if status == "IN_SESSION" and not transition and data_health == "DEGRADED"
                              else status)
            old_health = previous.get("data_health")
            if status == "IN_SESSION" and old_health in {"PASS", "DEGRADED"} and old_health != data_health:
                level = "DATA_RECOVERED" if data_health == "PASS" else "DATA_DEGRADED"
                LOG.info("market_data=%s round=%s", level, rid)
                if self.config["mode"] == "enabled":
                    queue(db, str_id(rid, level), f"Vibe Research {level}", level,
                          stamp.isoformat(), (stamp + timedelta(minutes=5)).isoformat())
            hk_close = previous.get("hk_close_breadth")
            comparison = (hk_close or {}).get("comparison", {})
            hk_close_complete = (hk_close and hk_close["status"] == "PASS" and (
                comparison.get("status") == "PASS" or comparison.get("reason") == "HK_CLOSE_COHORT_CHANGED"
            ))
            if (status == "CLOSED" and sessions(day) and coverage(day, "HK")["status"] != "NOT_VERIFIED"
                    and any(spec.get("hk_index") == "HSIDI" for spec in self.universe.values())
                    and (not hk_close or hk_close["date"] != str(day) or (
                        not hk_close_complete and stamp >=
                        datetime.fromisoformat(hk_close["checked_at"]) + timedelta(minutes=10)
                    ))):
                checked = fetch_close_breadth(day, stamp, attempts)
                if checked.get("reason") != "HK_SESSION_CLOSE_PENDING":
                    hk_close = checked | {"checked_at": stamp.isoformat()}
            if status == "CLOSED" and hk_close and hk_close["date"] == str(day):
                for code, spec in self.universe.items():
                    if spec.get("hk_index") == "HSIDI" and code in daily_trend:
                        daily_trend[code] = apply_hsidi_close(daily_trend[code], hk_close)
            report = {"run_id": rid, "report_version": self.config["report_version"],
                      "rule_version": self.config["rule_version"], "mode": self.config["mode"],
                      "formal_rule_status": self.config["formal_rule_status"], "config_sha256": self.config_id,
                      "config": self.config, "at": stamp.isoformat(), "status": monitor_status,
                      "session_date": str(day), "latest_valid_quote_at": last_valid, "results": results,
                      "data_health": data_health, "quote_health": quote_health, "minute_health": minute_health,
                      "strategy_readiness": strategy_readiness, "phase_transition": transition,
                      "calendar": {market: coverage(day, market) for market in ("CN", "HK")},
                      "heartbeat_max_age_seconds": self.params["health_max_age_seconds"],
                      "daily": daily, "daily_confirmed": len(daily) == len(candidates), "daily_trend": daily_trend,
                      "attempts": [{k: v for k, v in item.items() if k != "raw"} for item in attempts]}
            if joint_funding is not None:
                report["s1_joint_funding"] = joint_funding
            if hk_close is not None:
                report["hk_close_breadth"] = hk_close
            if hk_live is not None:
                report["hk_live_breadth"] = hk_live
            if hk_iopv is not None:
                report["hk_iopv_observation"] = hk_iopv
            if self.announcement_symbols:
                watches = {row["symbol"]: row for row in previous.get("disclosure_watches", [])}
                if not watches and previous.get("disclosure_watch"):
                    legacy = previous["disclosure_watch"]
                    watches[legacy["symbol"]] = legacy
                for symbol in sorted(self.announcement_symbols,
                                     key=lambda code: watches.get(code, {}).get("checked_at", "")):
                    checked = watches.get(symbol, {}).get("checked_at")
                    if checked and stamp - datetime.fromisoformat(checked) < timedelta(hours=1):
                        continue
                    watches[symbol] = refresh_disclosures(
                        db, symbol, stamp, Path(self.db_path).parent / "announcement-sources" / symbol,
                        send_alerts=self.config["mode"] == "enabled",
                    )
                    break
                report["disclosure_watches"] = [
                    watches.get(symbol, {"symbol": symbol, "status": "PENDING"}) for symbol in self.announcement_symbols
                ]
                if len(self.announcement_symbols) == 1:
                    report["disclosure_watch"] = report["disclosure_watches"][0]
            if self.decision_archive is not None:
                agenda = scan_archive(self.decision_archive, stamp)
                sync_local_events(db, agenda, stamp)
                report["decision_reviews"] = agenda["summary"]
            db.execute("INSERT INTO rounds VALUES (?,?,?)", (rid, stamp.isoformat(), encode(report)))
            db.executemany("""INSERT INTO attempts (round_id,scope,source,at,status,reason,raw)
                              VALUES (?,?,?,?,?,?,?)""",
                           [(rid, a["scope"], a["source"], a["at"], a["status"], a["reason"], a["raw"])
                            for a in attempts])
            db.commit()
            self.completed_windows = completed_windows
        self.publish(report)
        return report

    def closed_trends(self, candidates, quotes, daily, stamp, rid, attempts):
        tracked = {code: key for code, key in candidates.items() if self.universe[code]["role"] != "watch"}
        peers = {peer for code in tracked for peer in self.universe[code].get("peers", [])}
        history_keys = set(tracked.values()) | peers
        requested = sorted((set(candidates.values()) | peers) & quotes.keys())
        histories, closes = {}, {}

        def collect(key):
            local = []
            history = key in history_keys
            result = self.bars(key, stamp, local, closing=quotes[key]["quote"], include_history=history)
            return key, result, local

        with ThreadPoolExecutor(max_workers=4) as pool:
            for key, (result, source), local in pool.map(collect, requested):
                attempts.extend(local)
                if result is None:
                    continue
                if key in history_keys:
                    last, histories[key] = result
                else:
                    last = result
                closes[key] = {"status": "CONFIRMED", "date": last.end.date().isoformat(),
                               "close": last.close, "source": source, "round_id": rid}
        for code, key in candidates.items():
            if key in closes:
                daily[code] = closes[key]

        diagnostics = {}
        for code, key in tracked.items():
            required = self.universe[code].get("peers", [])
            result = evaluate_daily_trend(
                histories.get(key, ()), histories, required, stamp, closing_verified=key in histories,
            )
            result["evidence"] = {"round_id": rid, "symbol_source": closes.get(key, {}).get("source"),
                                  "peer_sources": {peer: closes.get(peer, {}).get("source") for peer in required}}
            diagnostics[code] = result
        return diagnostics

    @staticmethod
    def unknown(reason):
        return {path: {"status": "UNKNOWN", "missing": [reason]} for path in ("S1-A", "S1-B")}

    def review_joint_funding(self, db, results, stamp):
        current = {}
        for symbol, record in results.items():
            for path, stage in record.get("stages", {}).items():
                if stage["status"] == "TECHNICAL_TRIGGER" and stage["funding"]["status"] == "PASS":
                    current[symbol, path] = stage

        active = {}
        pending_pass_ids = []
        for uid, symbol, path, raw in db.execute(
            """SELECT id,symbol,path,trigger FROM events
               WHERE config_id=? AND closed_at IS NULL""", (self.config_id,),
        ):
            stage = json.loads(raw)
            funding = stage["funding"]
            if funding["status"] == "PASS":
                pending_pass_ids.append(uid)
            elif "SHARED_CANDIDATE_ALLOCATION_REQUIRED" not in funding.get("reasons", []):
                continue
            active[symbol, path] = stage

        # A newer evaluation supersedes the archived estimate for the same path.
        proposals = {}
        for (symbol, _), stage in (active | current).items():
            cost, loss = proposals.get(symbol, (0, 0))
            proposals[symbol] = (max(cost, stage["planned_cost_cny"]), max(loss, stage["gap_loss_cny"]))
        if len(proposals) < 2:
            return None

        joint = funding_group(self.ledger, proposals, self.config, stamp, self.holdings_view, self.accounts_snapshot)
        if joint["status"] != "PASS":
            reason = "SHARED_CANDIDATE_ALLOCATION_REQUIRED"
            for stage in current.values():
                stage["funding"] = stage["funding"] | {
                    "status": "PENDING_VERIFICATION", "reasons": [reason, *joint["reasons"]],
                }
            detail = encode({"reason": reason, "funding_reasons": joint["reasons"]})
            for uid in pending_pass_ids:
                changed = db.execute(
                    "UPDATE outbox SET state='SUPPRESSED', receipt=? WHERE id=? AND state='PENDING' AND kind='SIGNAL'",
                    (detail, uid),
                )
                if changed.rowcount:
                    db.execute("INSERT INTO delivery_attempts (notification_id,at,state,detail) VALUES (?,?,?,?)",
                               (uid, stamp.isoformat(), "SUPPRESSED", detail))
        return {"status": joint["status"], "symbols": sorted(proposals), "reasons": joint["reasons"]}

    def trigger(self, db, code, path, cutoff, stamp, stage):
        key = str_id(self.config_id, code, path, cutoff.isoformat())
        cursor = db.execute("INSERT OR IGNORE INTO events (id,symbol,path,config_id,at,trigger) VALUES (?,?,?,?,?,?)",
                            (key, code, path, self.config_id, stamp.isoformat(), encode(stage)))
        if cursor.rowcount and self.config["mode"] == "enabled" and stage["funding"]["status"] != "REJECTED":
            funding = "资金审核待核验" if stage["funding"]["status"] == "PENDING_VERIFICATION" else "资金审核通过"
            evidence = stage["evidence"]
            text = (f"【技术条件触发｜{code} {path}】{funding}。"
                    f"确认 {cutoff.isoformat()}，来源 {evidence['quote_source']}/{evidence['bar_source']}。"
                    f"观察 {stage['observe_min']}–{stage['observe_max']}，当前可执行估价 {stage['entry_price']}，"
                    f"超过 {stage['do_not_chase_above']} 不追，失效 {stage['invalidation']}，"
                    f"近端压力 {stage['near_pressure']}，净收益风险比 {stage['net_reward_risk']:.2f}。"
                    f"计划亏损 {stage['planned_loss_cny']:.2f}，跳空压力 {stage['gap_loss_cny']:.2f}。"
                    f"条件估算金额上限 {stage['planned_cost_cny']:.2f} 元，需复核共用余额。")
            queue(db, key, text, "SIGNAL", stamp.isoformat(), (stamp + timedelta(minutes=5)).isoformat())

    def structural_reentry_waits(self, db, code, cutoff):
        waits = {}
        for event_id, path, closed_at in db.execute(
            """SELECT id, path, closed_at FROM events
               WHERE symbol=? AND config_id=? AND close_reason='STRUCTURE_INVALIDATED'
                 AND julianday(closed_at) >= julianday(?)
               ORDER BY julianday(closed_at) DESC, rowid DESC""",
            (code, self.config_id, cutoff.isoformat()),
        ):
            if datetime.fromisoformat(closed_at) >= cutoff:
                waits.setdefault(path, {"reason": "WAIT_FOR_BAR_AFTER_STRUCTURAL_INVALIDATION",
                                        "event_id": event_id, "invalidated_at": closed_at})
        return waits

    def invalidate(self, db, code, quote, stamp):
        for key, path, at, payload, config_id in db.execute(
            "SELECT id,path,at,trigger,config_id FROM events WHERE symbol=? AND closed_at IS NULL", (code,)
        ):
            stage = json.loads(payload)
            reason = None
            if config_id != self.config_id:
                reason = "CONFIG_CHANGED"
            elif datetime.fromisoformat(at).astimezone(CN).date() != stamp.astimezone(CN).date():
                reason = "SESSION_EXPIRED"
            elif phase(stamp) == "CLOSED":
                reason = "SESSION_EXPIRED"
            elif quote and quote.price <= stage["invalidation"]:
                reason = "STRUCTURE_INVALIDATED"
            elif quote and quote.ask > stage["do_not_chase_above"]:
                reason = "ENTRY_RANGE_EXCEEDED"
            if not reason:
                continue
            db.execute("UPDATE events SET closed_at=?, close_reason=? WHERE id=?", (stamp.isoformat(), reason, key))
            delivery = db.execute("SELECT state FROM outbox WHERE id=?", (key,)).fetchone()
            if delivery and delivery[0] == "PENDING":
                db.execute("UPDATE outbox SET state='EXPIRED' WHERE id=?", (key,))
            if delivery and delivery[0] == "ACCEPTED" and self.config["mode"] == "enabled":
                queue(db, str_id(key, "invalid"), f"Vibe Research {code} {path} 观察失效 {reason}",
                      "INVALIDATION", stamp.isoformat(), (stamp + timedelta(minutes=10)).isoformat())

    def publish(self, report):
        self.report.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.report.with_name(f".{uuid4().hex}.json")
        tmp.write_text(encode(report) + "\n", encoding="utf-8")
        os.replace(tmp, self.report)


def str_id(*parts):
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["run", "once", "probe", "health", "notify-test"])
    parser.add_argument("--config", default=os.getenv("VIBE_MONITOR_CONFIG", DEFAULT_CONFIG))
    parser.add_argument("--db", default=os.getenv("VIBE_MONITOR_DB", DEFAULT_DB))
    parser.add_argument("--report", default=os.getenv("VIBE_MONITOR_REPORT", REPORT))
    parser.add_argument("--ledger", default=os.getenv("VIBE_LEDGER_PATH", ROOT / ".local" / "ledger.json"))
    parser.add_argument("--holdings-view", default=os.getenv("VIBE_HOLDINGS_VIEW"))
    parser.add_argument("--accounts-snapshot", default=os.getenv("VIBE_ACCOUNTS_SNAPSHOT"))
    parser.add_argument("--announcement-symbol", action="append")
    parser.add_argument("--decision-archive", type=Path, default=os.getenv("VIBE_DECISION_ARCHIVE"))
    parser.add_argument("--channel", choices=["off", "lark", "lark-webhook", "telegram", "macos"],
                        default=os.getenv("VIBE_NOTIFY_CHANNEL", "off"))
    parser.add_argument("--strict", action="store_true", help="health exits nonzero unless health_status is PASS")
    args = parser.parse_args()
    cfg = load_config(args.config)
    announcement_symbols = args.announcement_symbol or os.getenv("VIBE_ANNOUNCEMENT_SYMBOL", "").split(",")
    announcement_symbols = [symbol.strip() for symbol in announcement_symbols if symbol.strip()]
    try:
        for symbol in announcement_symbols:
            disclosure_market(symbol)
    except ValueError:
        parser.error("--announcement-symbol requires a supported Shanghai or Shenzhen security code")
    if args.action == "health":
        report = read_summary(args.db)
        health = {key: report.get(key) for key in ("run_id", "at", "status", "mode", "latest_valid_quote_at", "calendar", "decision_reviews",
                   "quote_health", "minute_health", "strategy_readiness", "disclosure_watch", "disclosure_watches")}
        health.update(health_snapshot(report, datetime.now(timezone.utc),
                                      cfg["engineering_assumptions"]["health_max_age_seconds"]))
        print(encode(health))
        if args.strict and health["health_status"] != "PASS":
            raise SystemExit(1)
        return
    if args.action == "notify-test":
        if args.channel == "off":
            parser.error("choose a notification test channel")
        key = uuid4().hex
        stamp = datetime.now(timezone.utc)
        with closing(connect(args.db)) as db:
            with db:
                queue(db, key, f"[TEST] Vibe Research V1.2 通知验收 {key[:8]}。无交易信号。",
                      "TEST", stamp.isoformat(), (stamp + timedelta(minutes=10)).isoformat())
            while True:
                drain(db, lambda uid, body: send(args.channel, uid, body), test_id=key)
                state, receipt, next_at = db.execute(
                    "SELECT state,receipt,next_at FROM outbox WHERE id=?", (key,)
                ).fetchone()
                if state != "PENDING" or args.channel not in {"lark", "lark-webhook", "telegram"}:
                    break
                # Keep the same notification key while retrying an ambiguous response.
                delay = datetime.fromisoformat(next_at) - datetime.now(timezone.utc)
                sleep(max(0, delay.total_seconds()))
        print(encode({"test_id": key[:8], "state": state, "receipt": json.loads(receipt) if receipt else None}))
        if state != "ACCEPTED":
            raise SystemExit(1)
        return

    if cfg["mode"] == "enabled" and args.channel not in {"lark", "lark-webhook", "telegram"}:
        parser.error("enabled mode requires a configured remote notification channel")
    monitor = Monitor(cfg, args.db, args.ledger, args.report, args.holdings_view, args.accounts_snapshot,
                      args.decision_archive, announcement_symbols=announcement_symbols)
    stopped = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    lock_path = Path(args.db).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("a monitor already holds this database lock")
        while not stopped.is_set():
            start = monotonic()
            try:
                result = monitor.acquire(args.action == "probe")
                LOG.info("run=%s status=%s latest_quote=%s", result["run_id"], result["status"],
                         result["latest_valid_quote_at"])
                if args.channel != "off":
                    with closing(connect(args.db)) as db:
                        drain(db, lambda uid, body: send(args.channel, uid, body),
                              shadow=cfg["mode"] == "shadow", allow_test=False)
            except Exception:
                if args.action != "run":
                    raise
                LOG.exception("monitor round failed")
            if args.action != "run":
                break
            stopped.wait(max(1, cfg["engineering_assumptions"]["poll_seconds"] - (monotonic() - start)))


if __name__ == "__main__":
    main()
