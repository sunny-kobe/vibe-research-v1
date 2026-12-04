from datetime import date
from decimal import Decimal

import pytest

from v1_2.fund_disclosures import FundHoldings, Holding, parse_nport
from v1_2.exposure import analyze


DAY = date(2026, 12, 1)
END = date(2026, 9, 30)
ISSUER = "LEI:5493006MHB84DD0ZWV18"


def form(series="S000002839", weight="60", value="600"):
    return f"""<SEC-DOCUMENT>0000036405-26-000657.txt
<ACCEPTANCE-DATETIME>20261127141454
<DOCUMENT>
<TYPE>NPORT-P
<XML>
<edgarSubmission xmlns="http://www.sec.gov/edgar/nport"><formData>
<genInfo><regCik>0000036405</regCik><seriesId>{series}</seriesId><repPdDate>2026-09-30</repPdDate></genInfo>
<fundInfo><netAssets>1000</netAssets></fundInfo>
<invstOrSecs>
<invstOrSec><name>Alphabet Inc</name><lei>5493006MHB84DD0ZWV18</lei><cusip>02079K305</cusip>
<assetCat>EC</assetCat><payoffProfile>Long</payoffProfile><invCountry>US</invCountry>
<valUSD>{value}</valUSD><pctVal>{weight}</pctVal></invstOrSec>
<invstOrSec><name>Alphabet Inc</name><lei>5493006MHB84DD0ZWV18</lei><cusip>02079K107</cusip>
<assetCat>EC</assetCat><payoffProfile>Long</payoffProfile><invCountry>US</invCountry>
<valUSD>50</valUSD><pctVal>5</pctVal></invstOrSec>
<invstOrSec><assetCat>DE</assetCat><payoffProfile>N/A</payoffProfile><pctVal>-2</pctVal></invstOrSec>
</invstOrSecs></formData></edgarSubmission>
</XML>
</DOCUMENT>""".encode()


def test_filing_identity_net_assets_denominator_and_same_issuer_classes():
    voo = parse_nport("VOO", form())
    assert voo.as_of == END
    assert voo.filed == date(2026, 11, 27)
    assert [item.issuer for item in voo.holdings] == [ISSUER, ISSUER]
    assert sum(x.weight for x in voo.holdings) == Decimal(".65")
    assert voo.excluded == {"DE": 1}
    with pytest.raises(ValueError, match="NPORT_IDENTITY_MISMATCH"):
        parse_nport("VOO", form(series="S000069448"))
    with pytest.raises(ValueError, match="NPORT_WEIGHT_MISMATCH"):
        parse_nport("VOO", form(weight="61"))
    with pytest.raises(ValueError, match="NPORT_EQUITY_OVER_NAV"):
        parse_nport("VOO", form(weight="120", value="1200"))


def test_combine_direct_equity_and_indirect_and_keep_missing_weights():
    fund = parse_nport("VOO", form())
    second = FundHoldings("QQQM", date(2026, 8, 31), date(2026, 10, 30),
                          "https://www.sec.gov/test", "fixture", "NPORT_LONG_COMMON",
                          (Holding("Alphabet", ISSUER, "02079K107", Decimal(".4"), "US"),), {})
    report = analyze({"VOO": ".30", "QQQM": ".20", "GOOGL": ".15", "159819": ".15",
                      "MISSING": ".10", "__CASH__": ".10"},
                     {"VOO": fund, "QQQM": second}, DAY, 120)
    first = report["issuers"][0]
    assert first["issuer"] == ISSUER
    assert first["direct_weight"] == Decimal(".15")
    assert first["indirect_weight"] == Decimal(".275")
    assert report["identified_equity_weight"] == Decimal(".425")
    assert report["unallocated_weight"] == Decimal(".475")
    pair = next(row for row in report["overlap"] if row["funds"] == ["QQQM", "VOO"])
    assert pair["known_overlap"] == Decimal(".4")
    assert pair["date_gap_days"] == 30


def test_filing_availability_cutoff_is_separate_from_holdings_date():
    voo = parse_nport("VOO", form())
    report = analyze({"VOO": 1}, {"VOO": voo}, date(2026, 10, 31), 120)
    assert report["funds"]["VOO"]["status"] == "NOT_YET_PUBLISHED"
    assert report["identified_equity_weight"] == 0


def test_reviewed_cn_reports_give_a_lower_bound_without_rescaling():
    from v1_2.exposure import disclosure_report

    report = disclosure_report({"159915": ".4", "159819": ".3", "515880": ".3"}, DAY)
    first = next(row for row in report["issuers"] if row["issuer"] == "CN:300308")
    assert first["total_weight"] == Decimal(".11469")
    assert report["funds"]["159915"]["identified_weight"] == Decimal(".5374")
    pair = next(row for row in report["overlap"] if row["funds"] == ["159915", "515880"])
    assert pair["known_overlap"] == Decimal(".2459")
    assert pair["status"] == "DISCLOSED_MINIMUM"
    core = disclosure_report({"159915": ".4", "563360": ".4", "520500": ".2"}, DAY)
    assert core["funds"]["563360"]["identified_weight"] == Decimal(".2023")
    assert core["identified_equity_weight"] == Decimal(".4347")
    pair = next(row for row in core["overlap"] if row["funds"] == ["159915", "563360"])
    assert pair["known_overlap"] == Decimal(".0783")
    assert pair["common_issuers"] == 3
    earlier = disclosure_report({"159915": ".5", "563360": ".5"}, date(2026, 10, 26))
    assert earlier["funds"]["563360"]["scope"] == "SEMIANNUAL_ALL_DISCLOSED_EQUITY"
    assert earlier["funds"]["563360"]["as_of"] == "2026-06-30"
    before_filing = disclosure_report({"159915": ".5", "563360": ".5"}, date(2026, 8, 28))
    assert before_filing["funds"]["563360"]["status"] == "NOT_YET_PUBLISHED"
    assert before_filing["overlap"][0]["known_overlap"] is None


def test_checkpoint_to_company_exposure_uses_confirmed_marked_values(tmp_path):
    from datetime import datetime
    from hashlib import sha256
    import json

    from v1_2.exposure import checkpoint_portfolio, disclosure_report

    def dump(name, data):
        body = json.dumps(data).encode()
        (tmp_path / name).write_bytes(body)
        return sha256(body).hexdigest()

    at = "2026-12-01T10:00:00+08:00"
    ref = {"as_of": at, "source_ref": "synthetic"}
    symbols = {"159915": 100, "300308": 100}
    source_digest = dump("holdings.json", {
        "today": "2026-12-01", "method": "average", "issues": [], "legacy": [],
        "holdings": [{"symbol": symbol, "shares": 100} for symbol in symbols],
        "trades": [{"symbol": symbol, "shares": 100, "type": "buy", "id": symbol,
                    "date": "2026-11-30", "created_at": "2026-11-30T01:00:00Z", "account": "one"}
                   for symbol in symbols],
    })
    snapshot_digest = dump("accounts.json", {
        "version": 1, "accounts": {
            "one": {**ref, "long_only": True, "cash": {"CNY": {"total": 400, "available": 400}},
                    "positions": symbols}
        }, "fx_cny_per_unit": {},
        "marks": {"159915": {**ref, "price": 5, "currency": "CNY"}, "300308": {**ref, "price": 1, "currency": "CNY"}},
    })
    dump("ledger.json", {"confirmed": True, "confirmed_at": at, "currency": "CNY",
                         "global_book_complete": True, "leverage": False, "account_scope": {"one": "broker"},
                         "positions": symbols, "account_snapshot_sha256": snapshot_digest,
                         "upstream_holdings_sha256": source_digest})
    dump("point.json", {"at": at, "ledger": "ledger.json", "holdings_view": "holdings.json",
                        "accounts_snapshot": "accounts.json"})
    weights, as_of, evidence = checkpoint_portfolio(tmp_path / "point.json", now=datetime.fromisoformat(at))
    report = disclosure_report(weights, as_of)
    assert report["cash_weight"] == Decimal(".4")
    issuer = next(row for row in report["issuers"] if row["issuer"] == "CN:300308")
    assert issuer["total_weight"] == Decimal(".1639")
    assert evidence["accounts_sha256"] == snapshot_digest
    (tmp_path / "accounts.json").write_text("{}")
    with pytest.raises(ValueError, match="ACCOUNT_SNAPSHOT_NOT_CONFIRMED"):
        checkpoint_portfolio(tmp_path / "point.json", now=datetime.fromisoformat(at))


def test_reviewed_semiconductor_and_hong_kong_holdings_preserve_nav_and_identity():
    from v1_2.exposure import disclosure_report

    weights = {"159819": ".25", "512480": ".25", "520500": ".25", "09926.HK": ".25"}
    report = disclosure_report(weights, DAY)
    assert report["funds"]["512480"]["identified_weight"] == Decimal(".4630")
    assert report["funds"]["520500"]["identified_weight"] == Decimal(".6941")
    a, = [issuer for issuer in report["issuers"] if issuer["issuer"] == "HK:09926"]
    assert a["direct_weight"] == Decimal(".25")
    assert a["indirect_weight"] == Decimal(".0273")
    overlap, = [row for row in report["overlap"] if row["funds"] == ["159819", "512480"]]
    assert overlap["known_overlap"] == Decimal(".1713")
    assert overlap["common_issuers"] == 3
    earlier = disclosure_report(weights, date(2026, 10, 26))
    assert earlier["funds"]["512480"]["status"] == "NOT_YET_PUBLISHED"
    assert earlier["funds"]["520500"]["scope"] == "SEMIANNUAL_ALL_DISCLOSED_EQUITY"
    assert earlier["funds"]["520500"]["as_of"] == "2026-06-30"


def test_semiannual_disclosed_stock_values_match_report_totals():
    from v1_2.fund_disclosures import load_reviewed_holdings

    funds = {fund.symbol: fund for fund in load_reviewed_holdings()
             if fund.coverage == "SEMIANNUAL_ALL_DISCLOSED_EQUITY"}
    assert {key: len(value.holdings) for key, value in funds.items()} == {
        "563360": 541, "159915": 121, "520500": 40,
    }
    for symbol, equity, nav in (
        ("563360", "31417354248.21", "31537227447.56"),
        ("159915", "46822438405.43", "46867797647.81"),
        ("520500", "2417767205.22", "2450465317.08"),
    ):
        weight = sum(row.weight for row in funds[symbol].holdings)
        assert abs(weight - Decimal(equity) / Decimal(nav)) < Decimal("1e-24")


def test_reviewed_cross_listings_combine_issuer_exposure_at_the_valuation_date():
    from v1_2.exposure import disclosure_report
    from v1_2.risk_policy import evaluate_policy

    weights = {"563360": ".4", "159915": ".4", "520500": ".2"}
    report = disclosure_report(weights, date(2026, 10, 26))
    pair = next(row for row in report["overlap"] if row["funds"] == ["520500", "563360"])
    assert pair["common_issuers"] == 3
    assert pair["known_overlap"].quantize(Decimal(".000001")) == Decimal(".008719")
    beone = next(row for row in report["issuers"] if row["issuer"] == "CN:688235")
    assert not any(row["issuer"] == "HK:06160" for row in report["issuers"])
    assert report["issuer_cross_listing_sources"]["CN:688235"]["hk"] == "HK:06160"
    direct = disclosure_report({"688235": ".50", "06160.HK": ".50"}, DAY)
    assert direct["issuers"][0]["total_weight"] == Decimal(1)
    early = disclosure_report({"688235": ".50", "06160.HK": ".50"}, date(2026, 4, 14))
    assert early["issuer_aliases"].get("HK:06160") is None
    policy = {"version": 1, "limits": {"theme_caps": {"beone": ".01"}},
              "themes": {"beone": ["CN:688235", "HK:06160"]},
              "scenarios": {"issuer": {"issuers": {"HK:06160": "-.1"}}}}
    assessed = evaluate_policy(report, policy)
    assert assessed["checks"][0]["observed"] == beone["total_weight"]
    assert assessed["scenarios"][0]["observed_contribution"] == Decimal("-.1") * beone["total_weight"]


def test_quarterly_stock_totals_detect_equity_limit_breach_with_partial_issuer_details():
    from v1_2.exposure import disclosure_report
    from v1_2.risk_policy import evaluate_policy

    report = disclosure_report({"159915": ".4", "563360": ".4", "520500": ".2"}, DAY)
    expected = sum(
        Decimal(weight) * Decimal(stocks) / Decimal(nav)
        for weight, stocks, nav in (
            (".4", "64834416359.16", "65042920483.81"),
            (".4", "36308602669.94", "36418612725.72"),
            (".2", "2604280614.39", "2640964254.45"),
        )
    )
    assert abs(report["known_equity_weight"] - expected) < Decimal("1e-25")
    assert report["identified_equity_weight"] == Decimal(".4347")
    assert report["funds"]["563360"]["stock_total_pages"] == (3, 8)
    policy = evaluate_policy(report, {"version": 1, "limits": {"max_equity_weight": ".90"}})
    assert policy["status"] == "BREACH"


def test_fund_sector_caps_keep_taxonomies_separate_and_block_unreconciled_aggregates():
    from v1_2.exposure import disclosure_report
    from v1_2.risk_policy import evaluate_policy

    report = disclosure_report({"159915": ".4", "563360": ".4", "520500": ".2"}, DAY)
    classes = report["fund_sector_classifications"]
    assert classes["CSRC"]["weights"]["C"] > Decimal(".58")
    assert Decimal(".197") < classes["BICS"]["weights"]["Health Care"] < Decimal(".198")
    assert classes["CSRC"]["unclassified_weight"] > Decimal(".20")
    checks = evaluate_policy(report, {"version": 1, "limits": {"sector_caps": {
        "CSRC:C": ".5", "BICS:Health Care": ".25", "Information Technology": ".1"
    }}})["checks"]
    assert [check["status"] for check in checks] == ["BREACH", "UNKNOWN", "UNKNOWN"]

    mismatch = disclosure_report({"512480": 1}, DAY)
    assert mismatch["funds"]["512480"]["sector_totals"]["status"] == "STOCK_TOTAL_MISMATCH"
    assert not mismatch["fund_sector_classifications"]
