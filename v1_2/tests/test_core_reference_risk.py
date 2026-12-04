from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from v1_2.calendar import CN, sessions


def test_core_reference_requires_shared_sessions_and_records_provider_fallback(tmp_path):
    from v1_1.portfolio_risk import CORE_REFERENCE, MemoryLoader, run_core_reference

    start, end = date(2026, 9, 1), date(2026, 12, 4)
    now = datetime(2026, 12, 5, tzinfo=CN)
    days = pd.DatetimeIndex(day for day in pd.date_range(start, end) if sessions(day.date()))
    frames, metadata = {}, {}
    for offset, symbol in enumerate(CORE_REFERENCE):
        prices = pd.Series([100 + day + (day % (offset + 3)) for day in range(len(days))], index=days)
        frames[symbol] = pd.DataFrame({"technical_close": prices, "close": prices})
        path = tmp_path / symbol.replace(".", "_") / "qfq" / "request" / "raw" / "tencent_sample.json"
        path.parent.mkdir(parents=True)
        provider_symbol = MemoryLoader._cn_symbol(symbol)
        path.write_text('{"data":{"' + provider_symbol + '":{"day":[["2026-09-01"]]}}}')
        metadata[symbol] = {"raw_refs": ["raw/" + path.name]}
    loader = SimpleNamespace(out_dir=tmp_path, metadata=metadata, _load=frames.__getitem__)

    result = run_core_reference(start, end, tmp_path, loader=loader, now=now)
    assert result["risk_xray"]["inputs"]["aligned_days"] == len(days)
    assert sum(result["risk_xray"]["risk_contribution"]["shares"].values()) == pytest.approx(1)
    assert result["provenance"]["563360.SH"]["price_basis"] == "TENCENT_DAY_FALLBACK"

    frames["563360.SH"] = frames["563360.SH"].drop(days[5])
    with pytest.raises(ValueError, match="CORE_RISK_INCOMPLETE_SESSION_COVERAGE"):
        run_core_reference(start, end, tmp_path, loader=loader, now=now)


def test_core_total_return_uses_unadjusted_ex_date_close_and_reviewed_window(tmp_path):
    import json

    from v1_1.portfolio_risk import CORE_REFERENCE, reviewed_actions, total_return_series

    start, ex, end = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    row = {"record_date": str(start), "ex_date": str(ex), "pay_date": str(end),
           "published_date": str(start), "cash_per_share": .1, "source": "https://example.test/notice"}
    document = {"version": 1, "start": str(start), "end": str(end), "funds": {
        symbol: {"cash_and_units_reviewed": True, "no_unit_changes": True, "sources": ["fixture"], "events": [row]}
        for symbol in CORE_REFERENCE}}
    path = tmp_path / "actions.json"
    path.write_text(json.dumps(document))
    funds, _ = reviewed_actions(path, start, end)
    indexes = pd.DatetimeIndex([start, ex, end])
    report = total_return_series(pd.Series([1, .9, .99], index=indexes), funds["563360.SH"])
    assert list(report) == pytest.approx([1, 1, 1.1])
    with pytest.raises(ValueError, match="CORE_RISK_ACTION_COVERAGE_UNVERIFIED"):
        reviewed_actions(path, start, date(2026, 12, 4))
    document["funds"]["563360.SH"]["no_unit_changes"] = False
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="CORE_RISK_ACTION_COVERAGE_UNVERIFIED"):
        reviewed_actions(path, start, end)
