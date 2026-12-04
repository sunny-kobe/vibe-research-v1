from datetime import datetime
import json

from v1_2.calendar import HK
from v1_2.hk_sources import parse_hkd_cny, parse_hsidi


NOW = datetime(2026, 12, 2, 18, 35, tzinfo=HK)


def test_parse_official_hsidi_values_with_source_and_timestamp():
    payload = {"code": "0", "data": [{"indexCode": "02198.00", "indexName": "Hang Seng Innovative Drug Index",
                                        "indexValue": "2329.95", "changePercentage": "+0.62",
                                        "indexTime": "2026-12-02 16:08:32"}]}
    result = parse_hsidi(payload, NOW, 10000)
    assert result["value"] == 2329.95
    assert result["change_pct"] == 0.62
    assert result["source_ref"].startswith("https://www.hsi.com.hk/")


def test_parse_tencent_hkd_cny_with_provider_timestamp():
    raw = 'v_whHKDCNY="310~港元人民币~HKDCNY~0.8497~0~20261202183142~0.8497~";'
    result = parse_hkd_cny(raw, NOW, 600)
    assert result == {"currency": "HKD", "cny_per_hkd": 0.8497,
                      "as_of": "2026-12-02T18:31:42+08:00",
                      "source_ref": "https://qt.gtimg.cn/q=whHKDCNY"}


def test_tencent_response_decoding_is_compatible_with_gb18030(monkeypatch):
    from v1_2 import hk_sources

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, _):
            return 'v_whHKDCNY="310~港元人民币~HKDCNY~0.8497~0~20261202183142~";'.encode("gb18030")

    monkeypatch.setattr(hk_sources, "urlopen", lambda *_args, **_kwargs: Response())
    assert "港元人民币" in hk_sources.read(hk_sources.HKDCNY_URL)


def test_closing_breadth_requires_a_complete_matching_official_roster():
    from decimal import Decimal

    import pytest

    from v1_2.hk_breadth import closing_breadth

    close_at = NOW.replace(hour=16, minute=0)
    members = {"hk00013": (Decimal("10.0"), Decimal("25.00"), Decimal("50")),
               "hk00460": (Decimal("9.0"), Decimal("-10.00"), Decimal("50"))}

    def row(symbol, price, reference, change, stamp="2026/12/02 16:08:18"):
        fields = [""] * 76
        for index, value in {0: "100", 2: symbol[2:], 3: price, 4: reference,
                             30: stamp, 32: change, 75: "HKD"}.items():
            fields[index] = value
        return f'v_{symbol}="{"~".join(fields)}";'

    first = row("hk00013", "10", "8", "25.00")
    second = row("hk00460", "9", "10", "-10.00")
    result = closing_breadth(first + second, members, close_at, NOW)
    assert (result["advancing"], result["declining"], result["unchanged"], result["total"]) == (1, 1, 0, 2)
    assert result["last_quote_at"] == "2026-12-02T16:08:18+08:00"
    with pytest.raises(ValueError, match="HK_CLOSE_MEMBER_COVERAGE:1/2"):
        closing_breadth(first, members, close_at, NOW)
    with pytest.raises(ValueError, match="HK_CLOSE_DUPLICATE"):
        closing_breadth(first + first + second, members, close_at, NOW)
    with pytest.raises(ValueError, match="HK_CLOSE_TIMESTAMP"):
        stale = row("hk00460", "9", "10", "-10.00", "2026/12/01 16:08:18")
        closing_breadth(first + stale, members, close_at, NOW)
    with pytest.raises(ValueError, match="HK_CLOSE_REPORT_MISMATCH"):
        wrong = row("hk00460", "8", "10", "-20.00")
        closing_breadth(first + wrong, members, close_at, NOW)
