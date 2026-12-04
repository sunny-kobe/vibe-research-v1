from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json

import pandas as pd
import pytest

from v1_2.opportunity_screen import EARNINGS_FIELDS, earnings_summary, validate_history
from v1_2.issuer_cash_flow import tie_issuer_reports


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


@pytest.fixture
def issuer_manifest(tmp_path):
    periods = ("2026-09-30", "2025-09-30")
    expected = tuple(dict(zip(EARNINGS_FIELDS, values, strict=True)) for values in ((120, 16, 14), (100, 12, 10)))
    reports = []
    for period, values, cash in zip(periods, expected, (30, 20), strict=True):
        year = period[:4]
        pdf = tmp_path / f"{year}.pdf"
        pdf.write_bytes(f"%PDF-1.6 synthetic fixture {year}".encode())
        reports.append({"period": period, "publication_date": year + "-10-23", "summary_page": 2,
                        "cash_flow_page": 16, "source": f"https://www1.hkexnews.hk/example/{year}.pdf",
                        "file": pdf.name, "sha256": sha256(pdf.read_bytes()).hexdigest(),
                        "values": values | {"operating_cash_flow_cum": cash}})
    file = tmp_path / "issuer.json"
    manifest = {"version": 1, "symbol": "601899", "basis": "CONSOLIDATED_YTD_CNY", "reports": reports}
    file.write_text(json.dumps(manifest))
    return file, manifest, periods, expected


def test_issuer_cash_flow_requires_identical_earnings_and_original_files(issuer_manifest):
    file, manifest, periods, expected = issuer_manifest
    reports = manifest["reports"]
    as_of = date(2026, 12, 5)
    result = tie_issuer_reports(file, "601899", periods, expected, as_of)
    assert result["growth"] == Decimal(".5")
    assert (result["current"], result["previous"]) == (30, 20)
    assert all("第 2、16 页" in reference for reference in result["sources"])
    reports[0]["values"]["net_profit_deducted_cum"] = 13
    file.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="ISSUER_REPORT_FINANCIAL_MISMATCH"):
        tie_issuer_reports(file, "601899", periods, expected, as_of)
    assert "cash_after_capex" not in result
    (file.parent / "2026.pdf").write_bytes(b"%PDF-1.6 changed")
    with pytest.raises(ValueError, match="ISSUER_REPORT_FINGERPRINT_MISMATCH"):
        tie_issuer_reports(file, "601899", periods, expected, as_of)


@pytest.mark.parametrize(("prior_expenditure", "prior_page", "previous", "growth"), [
    (8, 17, 12, Decimal(".5")),
    (22, 17, -2, None),
    (None, 17, None, None),
    (-1, 17, None, None),
    (8, None, None, None),
])
def test_issuer_cash_after_capex_requires_two_valid_periods(issuer_manifest, prior_expenditure,
                                                         prior_page, previous, growth):
    file, manifest, periods, expected = issuer_manifest
    current, prior = manifest["reports"]
    current["capital_expenditure_page"] = 16
    current["values"]["capital_expenditure_cum"] = 12
    if prior_page is not None:
        prior["capital_expenditure_page"] = prior_page
    if prior_expenditure is not None:
        prior["values"]["capital_expenditure_cum"] = prior_expenditure
    file.write_text(json.dumps(manifest))

    result = tie_issuer_reports(file, "601899", periods, expected, date(2026, 12, 5))
    assert result["growth"] == Decimal(".5")
    if previous is None:
        assert result["cash_after_capex"] is None
    else:
        assert result["cash_after_capex"] == {
            "current_capex": 12, "previous_capex": prior_expenditure,
            "current": 18, "previous": previous, "growth": growth,
        }
        assert "第 2、16、17 页" in result["sources"][1]
