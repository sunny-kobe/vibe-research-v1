from contextlib import closing
from datetime import datetime, timezone
import json

from v1_2.calendar import CN
from v1_2.disclosures import refresh_disclosures
from v1_2.state import connect


def test_disclosure_baseline_and_repeated_alert_are_deduplicated(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    published = now.astimezone(CN).date().isoformat()
    ids = ["AN" + "1" * 18]

    def feed(*args, **kwargs):
        rows = [
            {"art_code": ident, "notice_date": published + " 00:00:00", "title": "样例第三季度报告",
             "columns": [{"column_name": "三季度报告全文"}],
             "codes": [{"stock_code": "601899", "market_code": "1"}]}
            for ident in ids
        ]
        (tmp_path / "source.json").write_text(json.dumps({"data": {"list": rows}}, ensure_ascii=False))
        return {"out_dir": str(tmp_path), "envelope": {
            "status": "ok", "symbol": "601899", "market": "SH", "primary_source": "eastmoney",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "evidence": [{"symbol": "601899", "field": "announcement_title", "value": row["title"],
                          "period": published, "record_key": row["art_code"], "raw_ref": "source.json",
                          "note": f"https://pdf.dfcfw.com/pdf/H2_{row['art_code']}_1.pdf"} for row in rows],
        }}

    monkeypatch.setattr("v1_2.disclosures.fetch_endpoint", feed)
    with closing(connect(tmp_path / "state.db")) as db, db:
        baseline = refresh_disclosures(db, "601899", now, tmp_path, send_alerts=True)
        assert baseline["baseline"]
        assert baseline["recent"][0]["classification"] == "REPORT"
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
        ids.append("AN" + "2" * 18)
        assert refresh_disclosures(db, "601899", now, tmp_path, send_alerts=True)["new_count"] == 1
        assert refresh_disclosures(db, "601899", now, tmp_path, send_alerts=True)["new_count"] == 0
        assert db.execute("SELECT kind FROM outbox").fetchall() == [("DISCLOSURE",)]


def test_shenzhen_requires_official_attachment_and_exact_security(tmp_path):
    import pytest

    from v1_2.disclosures import parse_disclosures

    now = datetime(2026, 12, 5, 8, tzinfo=CN)
    path = "/disc/disk03/finalpage/2026-12-02/a123b4c5-d678-e901-2345-6789abcdef01.PDF"
    title = "宁德时代：关于回购公司A股股份的进展公告"
    raw = {"data": [{"attachPath": path, "attachFormat": "PDF", "publishTime": "2026-12-02 19:56:10",
                     "secCode": ["300750"], "title": title}]}
    source = tmp_path / "source.json"
    source.write_text(json.dumps(raw))
    result = {"out_dir": str(tmp_path), "envelope": {
        "symbol": "300750", "market": "SZ", "status": "ok", "primary_source": "szse",
        "fetched_at": now.isoformat(), "evidence": [{
            "symbol": "300750", "field": "announcement_title", "period": "2026-12-02", "value": title,
            "record_key": path, "raw_ref": source.name, "note": "https://disc.static.szse.cn/download" + path,
        }],
    }}
    row, = parse_disclosures(result, "300750", now)
    assert (row["classification"], row["classification_basis"]) == ("WATCH_ITEM", "TITLE_RULE")
    raw["data"][0]["secCode"] = ["300751"]
    source.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="DISCLOSURE_ROW_UNVERIFIED"):
        parse_disclosures(result, "300750", now)
