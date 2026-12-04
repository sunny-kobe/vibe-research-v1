from datetime import datetime
from decimal import Decimal

import pandas as pd
import pytest

from v1_2.opportunity_screen import EARNINGS_FIELDS, earnings_summary, validate_history


def test_pe_rank_excludes_current_suspensions_and_nonpositive_history(tmp_path):
    period = "2026-12-04"
    fetched = "2026-12-05T02:00:00+08:00"
    raw = tmp_path / "raw" / "pe.csv"
    raw.parent.mkdir()
    dates = pd.bdate_range(end=period, periods=255).strftime("%Y-%m-%d")
    rows = [f"{day},sh.601899,1,{10 if index < 126 else 20}" for index, day in enumerate(dates)]
    rows[-3:] = [f"{dates[-3]},sh.601899,0,5", f"{dates[-2]},sh.601899,1,-10",
                 f"{period},sh.601899,1,10"]
    raw.write_text("date,code,tradestatus,peTTM\n" + "\n".join(rows) + "\n", encoding="utf-8")
    provenance = {"symbol": "601899", "source": "baostock", "raw_ref": "raw/pe.csv"}
    result = {"out_dir": str(tmp_path), "envelope": {"status": "ok", "symbol": "601899",
              "market": "SH", "primary_source": "baostock", "evidence": [
        provenance | {"field": "pe_ttm_latest", "id": "quote", "value": 10, "unit": "倍",
                      "period": period, "fetched_at": fetched},
        provenance | {"field": "pe_ttm_traded_history_points", "value": 254},
    ]}}
    now = datetime.fromisoformat("2026-12-05T03:00:00+08:00")
    signal = validate_history(result, "601899", now)
    assert signal["percentile"] == Decimal(50)
    assert signal["observations"] == 252
    with pytest.raises(ValueError, match="PE_EVIDENCE_NOT_CURRENT"):
        validate_history(result, "601899", datetime.fromisoformat("2026-12-07T18:00:00+08:00"))
    raw.write_text(raw.read_text().replace("sh.601899", "sh.600519"), encoding="utf-8")
    with pytest.raises(ValueError, match="PE_ARCHIVE_IDENTITY_OR_DATES_INVALID"):
        validate_history(result, "601899", now)


def test_earnings_compares_matching_periods_and_does_not_invent_growth_from_losses():
    fetched = "2026-12-05T02:00:00+08:00"
    finished = "2026-12-05T02:01:00+08:00"
    now = datetime.fromisoformat("2026-12-05T03:00:00+08:00")
    metadata = {"symbol": "601899", "market": "CN", "evidence_scope": "COMPLETE",
                "captured_at": finished, "finished_at": finished, "sha256": "f" * 64}
    items = []
    for period, values in (("2026-09-30", (120, 15, 12)), ("2025-09-30", (100, -5, 8))):
        for field, value in zip(EARNINGS_FIELDS, values, strict=True):
            items.append({"field": field, "id": field + period, "period": period, "value": value,
                          "symbol": "601899", "currency": "CNY", "unit": "元", "source": "sina_abstract",
                          "endpoint": "akshare.stock_financial_abstract", "raw_ref": "raw/financials.csv",
                          "fetched_at": fetched})
    snapshot = {"evidence": {"items": items}}
    result = earnings_summary(snapshot, metadata, "601899", now)
    assert result["growth"] == dict(zip(EARNINGS_FIELDS, (Decimal(".2"), None, Decimal(".5")), strict=True))
    assert result["deducted_margin_change"] == Decimal(".02")
    assert all(row["id"] in result["source_ref"] for row in items)
    items[-1]["period"] = "2025-06-30"
    with pytest.raises(ValueError, match="SAME_PERIOD_FINANCIALS_INCOMPLETE"):
        earnings_summary(snapshot, metadata, "601899", now)
