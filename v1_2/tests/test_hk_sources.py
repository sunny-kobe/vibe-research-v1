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
