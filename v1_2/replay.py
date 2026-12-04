"""Public historical price-structure replay, with no live-signal side effects."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time
import hashlib
from pathlib import Path

from .calendar import CN, previous_trading_day
from .hk_participation_replay import replay_hk_participation
from .market import complete_bars, eastmoney_bars, tencent_bars
from .state import encode
from .strategy import load_config, pressure_above, round_tick, same_slot_volume, structures, trade_math


def replay(symbol, start, end, cfg, out):
    key = cfg["universe"][symbol]["exchange"] + symbol
    errors = []
    for name, fetch in (("eastmoney", lambda: eastmoney_bars(key, previous_trading_day(start), end)),
                        ("tencent", lambda: tencent_bars(key))):
        try:
            data, raw = fetch()
            for day in (start, end):
                complete_bars(data, datetime.combine(day, time(15), CN))
            break
        except (OSError, ValueError, TypeError) as exc:
            errors.append({"source": name, "reason": str(exc)[:180]})
    else:
        return {"symbol": symbol, "status": "UNKNOWN", "attempts": errors}
    payload = raw.encode()
    (out / f"{symbol}-{name}.txt").write_bytes(payload)
    p = cfg["engineering_assumptions"]
    days = {}
    for day in sorted({start, end}):
        bars = complete_bars(data, datetime.combine(day, time(15), CN))
        try:
            prior_end = datetime.combine(previous_trading_day(day), time(15), CN)
            prior = complete_bars(data, prior_end)
        except ValueError:
            prior = []
        counts = {key: Counter() for key in ("S1-A", "S1-B")}
        candidates = []
        for i, bar in enumerate(bars):
            history = bars[:i+1]
            for key, result in structures(history, p).items():
                structure = result["status"]
                counts[key][structure] += 1
                if structure == "STRUCTURE":
                    resistance = pressure_above(history, prior, bar.close, p["pivot_radius"])
                    risk_proxy = None
                    if resistance is not None:
                        tick = p["tick_cny"]
                        budget = cfg["stage_caps_cny"]["S1"]
                        risk = trade_math(round_tick(bar.close + tick * p["slippage_ticks_each_side"], tick),
                                          round_tick(result["invalidation"] - tick, tick),
                                          resistance, p, budget, budget / bar.close)
                        risk_proxy = risk["net_reward_risk"] if risk else None
                    candidates.append({"path": key, "through": bar.end.isoformat(),
                                       "near_pressure_price_only": resistance, "bar_close_rr_proxy": risk_proxy,
                                       "same_slot_volume": same_slot_volume(history, prior), **result})
        days[str(day)] = {"complete_bars": len(bars), "structures": counts, "candidates": candidates,
                          "full_signal": "UNKNOWN", "notifications_attempted": 0}
    return {"symbol": symbol, "status": "PRICE_STRUCTURE_ONLY", "source": name,
            "raw_sha256": hashlib.sha256(payload).hexdigest(), "attempts": errors, "days": days}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 11, 30))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 12, 1))
    parser.add_argument("--out", type=Path, default=Path("work/v1_2/replay"))
    parser.add_argument("--hk-breadth", action="store_true", help="reconstruct HSIDI from public minute snapshots")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg = load_config()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda symbol: replay(symbol, args.start, args.end, cfg, args.out),
                                cfg["universe"]))
    pay = {"report_version": "1.2", "rule_version": cfg["rule_version"],
           "implementation_version": cfg["implementation_version"], "evidence": "REAL_HISTORICAL_BARS",
           "risk_proxy_note": "completed bar close as proxy; no executable quote",
           "unavailable": ["historical participation", "executable quote/book", "user ledger"],
           "results": results}
    if args.hk_breadth:
        pay["unavailable"] = ["historical participation for other instruments", "published intraday IOPV",
                              "executable quote/book", "user ledger"]
        pay["hk_participation"] = replay_hk_participation((args.start, args.end), args.out)
        for result in results:
            if result["symbol"] == "520500":
                for day, record in result.get("days", {}).items():
                    windows = pay["hk_participation"][day].get("windows", {})
                    for candidate in record["candidates"]:
                        candidate["hk_minute_participation"] = windows.get(candidate["through"], {"status": "UNKNOWN"})
    (args.out / "summary.json").write_text(encode(pay) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
