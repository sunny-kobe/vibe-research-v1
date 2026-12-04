from datetime import datetime
from decimal import Decimal

import pandas as pd
import pytest

from v1_2.opportunity_screen import validate_history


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
