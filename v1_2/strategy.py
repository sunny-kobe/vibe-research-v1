"""Deterministic, versioned S1 engineering assumptions."""
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from math import floor, isfinite
import json
from pathlib import Path

from .accounts import amount, value_snapshot
from .calendar import CN, sessions
from .portfolio import position_code, quantity, reconcile

DEFAULT_CONFIG = Path(__file__).with_name("strategy-v3.5.json")


def validate_hk_context(context, quote, now, params):
    """Validate timestamped Hong Kong evidence without accepting placeholders."""
    missing = []
    if not isinstance(context, dict):
        return {"status": "UNKNOWN", "missing": ["HK_CONTEXT"], "participation": False}

    session = context.get("session")
    if session not in {"IN_SESSION", "LUNCH", "CLOSED", "PRE_OPEN"}:
        missing.append("HK_SESSION")
    elif session != "IN_SESSION":
        missing.append("HK_SESSION_NOT_SYNCHRONIZED")

    evidence_times = []

    def evidence(row, required):
        if not isinstance(row, dict) or any(row.get(key) in (None, "") for key in required):
            return None
        try:
            observed = datetime.fromisoformat(row["as_of"])
        except (TypeError, ValueError):
            return None
        if observed.utcoffset() is None:
            return None
        age = (now - observed).total_seconds()
        if age < 0 or age > params["quote_max_age_seconds"]:
            return None
        evidence_times.append(observed)
        return row

    index = evidence(context.get("index"), ("value", "change_pct", "as_of", "source_ref"))
    try:
        index_valid = index is not None and isfinite(float(index["value"])) and float(index["value"]) > 0
    except (TypeError, ValueError, OverflowError):
        index_valid = False
    if not index_valid:
        missing.append("HK_INDEX_EVIDENCE")

    breadth = evidence(context.get("breadth"),
                       ("advancing", "declining", "total", "improving", "as_of", "source_ref"))
    if breadth is None:
        missing.append("HK_BREADTH_EVIDENCE")
    else:
        try:
            advancing, declining, total = (int(breadth[key]) for key in ("advancing", "declining", "total"))
            if min(advancing, declining, total) < 0 or total <= 0 or advancing + declining > total:
                raise ValueError
            if breadth["improving"] is not True:
                missing.append("HK_BREADTH_NOT_IMPROVING")
        except (TypeError, ValueError, OverflowError):
            missing.append("HK_BREADTH_EVIDENCE")

    iopv = evidence(context.get("iopv"), ("value", "as_of", "source_ref"))
    if iopv is None:
        missing.append("HK_IOPV_EVIDENCE")
    else:
        try:
            if not isfinite(float(iopv["value"])) or float(iopv["value"]) <= 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            missing.append("HK_IOPV_EVIDENCE")

    fx = evidence(context.get("fx"), ("currency", "cny_per_hkd", "as_of", "source_ref"))
    if fx is None or fx.get("currency") != "HKD":
        missing.append("HK_FX_EVIDENCE")
    else:
        try:
            if not isfinite(float(fx["cny_per_hkd"])) or float(fx["cny_per_hkd"]) <= 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            missing.append("HK_FX_EVIDENCE")

    premium_pct = None
    if quote is None or iopv is None:
        missing.append("HK_PREMIUM_UNAVAILABLE")
    else:
        try:
            premium_pct = (float(quote.price) - float(iopv["value"])) / float(iopv["value"])
            if not isfinite(premium_pct):
                raise ValueError
            if abs(premium_pct) > params["hk_max_premium_pct"]:
                missing.append("HK_PREMIUM_LIMIT")
        except (TypeError, ValueError, ZeroDivisionError, OverflowError):
            missing.append("HK_PREMIUM_UNAVAILABLE")

    if len(evidence_times) > 1:
        span = (max(evidence_times) - min(evidence_times)).total_seconds()
        if span > params["quote_max_age_seconds"]:
            missing.append("HK_EVIDENCE_NOT_SYNCHRONIZED")

    return {"status": "PASS" if not missing else "UNKNOWN", "missing": sorted(set(missing)),
            "participation": not any(item in missing for item in
                                     ("HK_BREADTH_EVIDENCE", "HK_BREADTH_NOT_IMPROVING")),
            "premium_pct": premium_pct, "session": session}


def load_config(path=DEFAULT_CONFIG):
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    if cfg["rule_version"] != "V3.5" or cfg["report_version"] != "1.2":
        raise ValueError("unexpected strategy version")
    params = cfg["engineering_assumptions"]
    if not 30 <= params["poll_seconds"] <= 60 or not 0 < params["quote_max_age_seconds"] <= 120:
        raise ValueError("monitor cadence or quote age outside supported bounds")
    if type(params["pivot_radius"]) is not int or not 1 <= params["pivot_radius"] <= 5:
        raise ValueError("invalid pivot radius")
    if type(params["structure_bars"]) is not int or not 2 * params["pivot_radius"] + 5 <= params["structure_bars"] <= 24:
        raise ValueError("invalid structure window")
    if cfg["mode"] not in {"shadow", "enabled"}:
        raise ValueError("invalid monitor mode")
    if cfg["mode"] == "enabled" and (
        cfg["formal_rule_status"] != "VERIFIED"
        or cfg["activation_evidence"]["live_data_reviewed"] is not True
        or cfg["activation_evidence"]["mobile_test_confirmed"] is not True
    ):
        raise ValueError("formal rule, live data and mobile delivery acceptance are required")
    return cfg


def round_tick(price, tick):
    return float((Decimal(str(price)) / Decimal(str(tick))).quantize(
        Decimal(1), rounding=ROUND_HALF_UP) * Decimal(str(tick)))


def pivots(bars, field, radius):
    prices = [getattr(bar, field) for bar in bars]
    fn = max if field == "high" else min
    return [prices[i] for i in range(radius, len(prices) - radius)
            if prices[i] == fn(prices[i-radius:i+radius+1])
            and prices[i-radius:i+radius+1].count(prices[i]) == 1]


def nearest_resistance(bars, price, radius):
    highs = [bar.high for bar in bars]
    levels = [value for i, value in enumerate(highs)
              if radius <= i < len(highs) - radius
              and value == max(highs[i-radius:i+radius+1])
              and value > price]
    return min(levels, default=None)


def structures(bars, p):
    if bars:
        last = bars[-1].end
        day_periods = sessions(last.date())
        current = next((start for start, end in day_periods if start < last.time() <= end), None)
        bars = [bar for bar in bars if bar.end.date() == last.date() and current and current < bar.end.time()]
    if len(bars) < p["structure_bars"]:
        return {path: {"status": "UNKNOWN", "reason": "MINUTE_HISTORY"} for path in ("S1-A", "S1-B")}
    recent = bars[-p["structure_bars"]:]
    base, launch, setup, last = recent[:-4], recent[-4], recent[-3:-1], recent[-1]
    radius = p["pivot_radius"]
    base_volume = sorted(bar.volume for bar in base)[len(base) // 2]
    setup_volume = sum(bar.volume for bar in setup) / len(setup)
    low = min(bar.low for bar in setup)
    high = max(bar.high for bar in setup)
    lows = pivots(base, "low", radius)
    support = max((value for value in lows if value <= low), default=None)
    pressure = max(bar.high for bar in base)
    common = {
        "re_strength": last.close > high and last.close > last.open,
        "recovery_volume": last.volume >= setup_volume * p["recovery_volume_ratio"],
    }
    a = common | {
        "support": support is not None and (low - support) / support <= p["support_distance_pct"],
        "shrinking_pullback_volume": setup_volume <= base_volume * p["pullback_volume_ratio"],
        "pullback": low < launch.close and setup[-1].close < launch.close,
        "higher_low_or_reclaim": setup[-1].low > setup[0].low or last.close > launch.high,
    }
    b = common | {
        "breakout": launch.close > pressure and launch.close > launch.open,
        "breakout_volume": launch.volume >= base_volume * p["breakout_volume_ratio"],
        "holds_breakout": low >= pressure * (1 - p["hold_depth_pct"])
        and all(bar.close >= pressure for bar in setup),
        "consolidation": (high - low) / pressure <= p["hold_width_pct"],
        "absorption": setup[-1].close >= setup[0].close and setup_volume <= launch.volume,
    }
    return {
        "S1-A": {"status": "STRUCTURE" if all(a.values()) else "NO_SIGNAL", "conditions": a,
                 "support": support, "invalidation": low, "confirm_price": last.close,
                 "setup_volume": setup_volume, "baseline_volume": base_volume},
        "S1-B": {"status": "STRUCTURE" if all(b.values()) else "NO_SIGNAL", "conditions": b,
                 "support": pressure, "invalidation": min(low, pressure), "confirm_price": last.close,
                 "setup_volume": setup_volume, "baseline_volume": base_volume},
    }


def pressure_above(current, prior, price, radius):
    levels = [nearest_resistance(current, price, radius), nearest_resistance(prior, price, radius)]
    if prior:
        levels.append(max(bar.high for bar in prior))
    return min((level for level in levels if level is not None and level > price), default=None)


def trade_math(entry, stop, resistance, params, budget, available):
    tick = params["tick_cny"]
    slippage = tick * params["slippage_ticks_each_side"]
    lot = params["minimum_lot"]
    rate, minimum = params["commission_rate"], params["minimum_commission_cny"]

    def commission(price, qty):
        return max(minimum, price * qty * rate)

    qty = floor(max(0, budget - minimum) / (entry * lot)) * lot
    qty = min(qty, floor(available / lot) * lot)
    while qty > 0 and entry * qty + commission(entry, qty) > budget:
        qty -= lot
    if qty <= 0:
        return None
    cost = entry * qty + commission(entry, qty)
    target_fill = round_tick(resistance - slippage, tick)
    stop_fill = round_tick(stop - slippage, tick)
    gap_fill = max(tick, round_tick(min(stop_fill, entry * (1 - params["gap_stress_pct"])), tick))
    if stop_fill <= 0 or target_fill <= 0:
        return None

    def proceeds(price):
        return price * qty - commission(price, qty)

    loss = cost - proceeds(stop_fill)
    reward = proceeds(target_fill) - cost
    return {"net_reward_risk": reward / loss if loss > 0 else None, "planned_loss_cny": loss,
            "gap_loss_cny": cost - proceeds(gap_fill), "planned_cost_cny": cost, "quantity": qty,
            "gap_fill": gap_fill, "entry_fee_cny": commission(entry, qty), "target_fill": target_fill,
            "stop_fill": stop_fill}


def same_slot_volume(current, prior):
    if len(current) < 4:
        return None
    last_four = current[-4:]
    past = {bar.end.time(): bar for bar in prior}
    if any(bar.end.time() not in past for bar in last_four):
        return None
    matched = [past[bar.end.time()] for bar in last_four]
    if any(bar.volume <= 0 for bar in matched):
        return None
    return {"prior_date": matched[-1].end.date().isoformat(),
            "slots": [bar.end.time().isoformat() for bar in last_four],
            "current_volume": [bar.volume for bar in last_four],
            "prior_volume": [bar.volume for bar in matched],
            "ratios": [bar.volume / old.volume for old, bar in zip(matched, last_four)]}


def pending_commitments(data, universe, pending_cny):
    orders = data.get("pending_orders")
    if "pending_orders" not in data:
        return None
    if not isinstance(orders, list):
        raise ValueError("invalid pending orders")
    reserved, seen = {}, set()
    unreserved_cash = Decimal(0)
    for order in orders:
        ident, code = order["order_id"], order["symbol"]
        remaining = amount(order["remaining_cny"])
        held = order["cash_already_reserved"]
        if (not isinstance(ident, str) or not ident.strip() or ident in seen
                or code not in universe or not universe[code].get("category")
                or remaining <= 0 or type(held) is not bool):
            raise ValueError("invalid pending order")
        seen.add(ident)
        reserved[code] = reserved.get(code, Decimal(0)) + remaining
        if not held:
            unreserved_cash += remaining
    if unreserved_cash != pending_cny:
        raise ValueError("pending order cash does not reconcile")
    return {code: float(value) for code, value in reserved.items()}


def funding(path, symbol, cfg, now, planned_cost, gap_loss, holdings_view=None, accounts_snapshot=None,
            *, ledger_data=None):
    return funding_group(path, {symbol: (planned_cost, gap_loss)}, cfg, now, holdings_view, accounts_snapshot,
                         ledger_data=ledger_data)


def funding_group(path, proposals, cfg, now, holdings_view=None, accounts_snapshot=None, *, ledger_data=None):
    """Review simultaneous proposals against a single confirmed CNY ledger."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8")) if ledger_data is None else ledger_data
        confirmed_at = datetime.fromisoformat(data["confirmed_at"])
        elapsed = (now - confirmed_at).total_seconds()
        if data["confirmed"] is not True or data["currency"] != "CNY" or not (
            0 <= elapsed <= cfg["engineering_assumptions"]["ledger_max_age_seconds"]
        ):
            raise ValueError("ledger missing confirmation or expired")
        pending = amount(data["pending_cny"])
        committed = float(pending)
        pending_by_symbol = pending_commitments(data, cfg["universe"], pending)
        unallocated_risk, open_risk, theme_room = (
            float(amount(data[key])) for key in ("remaining_loss_budget_cny", "open_risk_cny",
                                                 "remaining_theme_budget_cny")
        )
        if data["global_book_complete"] is not True or data["leverage"] is not False:
            raise ValueError("global risk evidence missing")
        fills = data["fills"]
        positions = data["positions"]
        if not isinstance(fills, list) or not isinstance(positions, dict):
            raise ValueError("invalid fills or positions")
        invested = {key: 0.0 for key in cfg["universe"]}
        categories = {key: 0.0 for key in cfg["category_caps_cny"]}
        for fill in fills:
            code, value = fill["symbol"], float(amount(fill["deployed_cny"]))
            if code not in invested or not isfinite(value) or value < 0:
                raise ValueError("invalid fill")
            invested[code] += value
            category = cfg["universe"][code].get("category")
            if category in categories:
                categories[category] += value
        if min(committed, unallocated_risk, open_risk, theme_room) < 0:
            raise ValueError("invalid cash or risk values")
        for key, shares in positions.items():
            position_code(key)
            units = quantity(shares)
            if key in invested and units and cfg["universe"][key].get("category") and not invested[key]:
                raise ValueError("unreconciled tactical position")
    except (OSError, TypeError, ValueError, KeyError, OverflowError):
        return {"status": "PENDING_VERIFICATION", "reasons": ["CONFIRMED_LEDGER_REQUIRED"]}

    reconciliation = {"status": "NOT_RECONCILED"}
    if holdings_view:
        reconciliation = reconcile(holdings_view, positions, confirmed_at.astimezone(CN).date())
        if reconciliation["status"] != "MATCHED":
            return {"status": "PENDING_VERIFICATION", "reasons": reconciliation["reasons"],
                    "positions_evidence": reconciliation}
        if data.get("upstream_holdings_sha256") != reconciliation["holdings_sha256"]:
            return {"status": "PENDING_VERIFICATION", "reasons": ["HOLDINGS_SNAPSHOT_NOT_CONFIRMED"],
                    "positions_evidence": reconciliation}
    elif cfg["mode"] == "enabled":
        return {"status": "PENDING_VERIFICATION", "reasons": ["UPSTREAM_HOLDINGS_VIEW_REQUIRED"]}

    account_evidence = {"status": "MANUAL_ONLY"}
    if accounts_snapshot:
        if reconciliation["status"] != "MATCHED":
            return {"status": "PENDING_VERIFICATION", "reasons": ["UPSTREAM_HOLDINGS_VIEW_REQUIRED"]}
        fingerprint = data.get("account_snapshot_sha256")
        if not isinstance(fingerprint, str) or len(fingerprint) != 64:
            return {"status": "PENDING_VERIFICATION", "reasons": ["ACCOUNT_SNAPSHOT_NOT_CONFIRMED"]}
        account_evidence, balances = value_snapshot(
            accounts_snapshot, holdings_view, reconciliation["holdings_sha256"],
            data.get("account_scope"), data.get("funding_account"), positions,
            now - timedelta(seconds=cfg["engineering_assumptions"]["ledger_max_age_seconds"]),
            confirmed_at, fingerprint,
        )
        if balances is None:
            return {"status": "PENDING_VERIFICATION", "reasons": [account_evidence["reason"]],
                    "positions_evidence": reconciliation, "account_evidence": account_evidence}
        cash, nav, exposure = map(float, (balances["available_cny"], balances["nav_cny"], balances["securities_cny"]))
    elif cfg["mode"] == "enabled":
        return {"status": "PENDING_VERIFICATION", "reasons": ["ACCOUNT_SNAPSHOT_REQUIRED"],
                "positions_evidence": reconciliation}
    else:
        try:
            cash, nav, exposure = (float(amount(data[key])) for key in (
                "cash_cny", "global_nav_cny", "global_equity_cny",
            ))
        except (KeyError, ValueError):
            return {"status": "PENDING_VERIFICATION", "reasons": ["MANUAL_BALANCES_REQUIRED"]}
        if min(cash, exposure) < 0 or nav <= 0:
            return {"status": "PENDING_VERIFICATION", "reasons": ["MANUAL_BALANCES_REQUIRED"]}

    if pending_by_symbol is None and cfg["mode"] == "enabled" and committed:
        return {"status": "PENDING_VERIFICATION", "reasons": ["PENDING_ORDER_SCOPE_REQUIRED"],
                "positions_evidence": reconciliation, "account_evidence": account_evidence}
    pending_categories = {}
    stage_pending = committed if pending_by_symbol is None else sum(pending_by_symbol.values())
    if pending_by_symbol is None:
        pending_categories = {key: committed for key in categories}
        pending_by_symbol = {}
    else:
        for code, value in pending_by_symbol.items():
            category = cfg["universe"][code]["category"]
            pending_categories[category] = pending_categories.get(category, 0) + value

    planned_categories = {}
    allocated = set(proposals)
    allocated.update(code for code in invested if invested[code] or quantity(positions.get(code, 0))
                     or pending_by_symbol.get(code, 0))
    for code, (cost, _) in proposals.items():
        category = cfg["universe"][code]["category"]
        planned_categories[category] = planned_categories.get(category, 0) + cost
    planned_cost = sum(cost for cost, _ in proposals.values())
    gap_losses = [gap_loss for _, gap_loss in proposals.values()]

    reasons = []
    if any((spec.get("replaces") in allocated and code in allocated
            and (code in proposals or spec["replaces"] in proposals))
           for code, spec in cfg["universe"].items()):
        reasons.append("COMPETING_GROWTH_ALLOCATION")
    if sum(categories.values()) + stage_pending + planned_cost > min(cfg["stage_caps_cny"]["S1"], cfg["total_cap_cny"]):
        reasons.append("SHARED_STAGE_BUDGET")
    if any(categories[category] + pending_categories.get(category, 0) + cost > cfg["category_caps_cny"][category]
           for category, cost in planned_categories.items()):
        reasons.append("CATEGORY_BUDGET")
    if cash - committed - planned_cost < cfg["minimum_cash_cny"]:
        reasons.append("CASH_RESERVE")
    if exposure + stage_pending + planned_cost > nav * cfg["global_equity_cap"]:
        reasons.append("GLOBAL_EQUITY_CAP")
    if planned_cost > theme_room:
        reasons.append("THEME_BUDGET")
    if (max(gap_losses) > nav * cfg["single_trade_loss_hard_cap"] or sum(gap_losses) > unallocated_risk
            or open_risk + sum(gap_losses) > nav * cfg["open_loss_cap"]):
        reasons.append("LOSS_BUDGET")
    return {"status": "REJECTED" if reasons else "PASS", "reasons": reasons,
            "positions_evidence": reconciliation, "account_evidence": account_evidence}


def evaluate(symbol, bars, quote, quote_status, peers, cfg, now, ledger_path, hk=None, prior_bars=(), holdings_view=None, accounts_snapshot=None):
    p = cfg["engineering_assumptions"]
    instrument = cfg["universe"][symbol]
    results = structures(bars, p)
    comparison = same_slot_volume(bars, prior_bars)
    for result in results.values():
        result["price_structure_status"] = result["status"]
        result["funding"] = {"status": "NOT_EVALUATED"}
        result["buy_permission"] = "WITHHELD"
        result["participation"] = peers
        result["same_slot_volume"] = comparison
        missing = []
        if quote is None or quote_status != "PASS":
            missing.append("LIVE_QUOTE")
        hk_quality = None
        if instrument.get("hk_evidence_required"):
            hk_quality = validate_hk_context(hk, quote, now, p)
            result["hk_context"] = hk_quality
            result["participation"] = {"hk_breadth": hk_quality["participation"]}
            missing.extend(hk_quality["missing"])
        elif not peers or not all(value is not None for value in peers.values()):
            missing.append("SYNCHRONIZED_PARTICIPATION")
        if comparison is None:
            missing.append("PRIOR_SAME_SLOT_VOLUME")
        if missing:
            result.update(status="UNKNOWN", missing=missing)
            continue
        if result["status"] != "STRUCTURE":
            continue
        tick = p["tick_cny"]
        slippage = tick * p["slippage_ticks_each_side"]
        cap = round_tick(result["confirm_price"] * (1 + p["max_entry_extension_pct"]), tick)
        entry = round_tick(quote.ask + slippage, tick)
        stop = round_tick(result["invalidation"] - tick, tick)
        resistance = pressure_above(bars, prior_bars, quote.ask, p["pivot_radius"])
        result.update(near_pressure=resistance, invalidation=stop, entry_price=entry,
                      observe_min=result["confirm_price"], observe_max=cap, do_not_chase_above=cap,
                      settlement_days=instrument["settlement_days"], currency=quote.currency)
        expected_limits = tuple(round_tick(Decimal(str(quote.reference)) * (1 + Decimal(str(offset))), tick)
                                for offset in (instrument["limit"], -instrument["limit"]))
        book = (expected_limits == (quote.upper, quote.lower) and 0 < quote.bid <= quote.ask < quote.upper and quote.bid > quote.lower
                and quote.ask_size > 0 and quote.bid_size > 0)
        result["conditions"].update(
            participation=(hk_quality["participation"] if hk_quality is not None
                           else all(value > 0 for value in peers.values())),
            executable=book and entry < quote.upper and
            (quote.ask - quote.bid) / quote.ask <= p["max_spread_pct"] and quote.amount >= p["min_amount_cny"],
            within_entry=stop > 0 and result["confirm_price"] <= entry <= cap,
            order_book_depth=quote.ask_size >= p["minimum_lot"],
        )
        if not all(result["conditions"][key] for key in ("executable", "within_entry", "order_book_depth")):
            result.update(status="REJECTED", reason="PRICE_OR_LIQUIDITY")
            continue
        if resistance is None:
            result.update(status="UNKNOWN", missing=["NEAR_PRESSURE_UNAVAILABLE"])
            continue
        risk = trade_math(entry, stop, resistance, p, cfg["stage_caps_cny"]["S1"], quote.ask_size)
        if risk is None:
            result.update(status="REJECTED", reason="TRADE_MATH_UNAVAILABLE")
            continue
        result.update(risk)
        ratio = risk["net_reward_risk"]
        result["conditions"]["reward_risk"] = ratio is not None and ratio >= p["minimum_reward_risk"]
        if not all(result["conditions"].values()):
            result["status"] = "REJECTED"
            continue
        result["status"] = "TECHNICAL_TRIGGER"
        result["funding"] = funding(ledger_path, symbol, cfg, now, risk["planned_cost_cny"],
                                    risk["gap_loss_cny"], holdings_view, accounts_snapshot)
    return results
