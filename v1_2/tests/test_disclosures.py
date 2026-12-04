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
