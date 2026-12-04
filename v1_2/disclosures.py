"""Watch verified announcement identities from the existing upstream feed."""
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re

from v1_1.data_quality import fetch_endpoint

from .calendar import CN
from .state import encode, queue

REPORT_TYPES = {"年报全文", "半年报全文", "一季度报告全文", "三季度报告全文", "年度报告全文", "半年度报告全文"}
WATCH_TYPES = {"回购预案", "回购报告书", "回购实施公告", "回购进展情况", "提供/对外担保公告",
               "股权转让", "签订协议", "业绩预告", "业绩快报", "重大资产重组"}


def parse_disclosures(result, symbol, now):
    envelope = result["envelope"]
    pulled = datetime.fromisoformat(envelope["fetched_at"])
    if (envelope.get("status") != "ok" or envelope.get("symbol") != symbol
            or envelope.get("market") != "SH" or envelope.get("primary_source") != "eastmoney"
            or pulled.utcoffset() is None or not now - timedelta(minutes=5) <= pulled <= now):
        raise ValueError("DISCLOSURE_FEED_UNVERIFIED")
    items = envelope["evidence"]
    refs = {row["raw_ref"] for row in items}
    if len(refs) != 1:
        raise ValueError("DISCLOSURE_SOURCE_REFERENCE_UNVERIFIED")
    root = Path(result["out_dir"]).resolve()
    raw_path = (root / next(iter(refs))).resolve()
    if not raw_path.is_relative_to(root):
        raise ValueError("DISCLOSURE_SOURCE_REFERENCE_UNVERIFIED")
    raw = raw_path.read_bytes()
    notice_rows = json.loads(raw)["data"]["list"]
    source = {row["art_code"]: row for row in notice_rows}
    if len(source) != len(notice_rows):
        raise ValueError("DISCLOSURE_DUPLICATE_SOURCE_ID")
    disclosure_date = now.astimezone(CN).date()
    digest = sha256(raw).hexdigest()
    output = []
    seen = set()
    for row in items:
        ident = row["record_key"]
        original = source[ident]
        day = date.fromisoformat(row["period"])
        title = row["value"]
        url = f"https://pdf.dfcfw.com/pdf/H2_{ident}_1.pdf"
        if (ident in seen or not re.fullmatch(r"AN\d{18}", ident)
                or row.get("field") != "announcement_title" or row.get("symbol") != symbol
                or day > disclosure_date or original["notice_date"][:10] != day.isoformat()
                or not isinstance(title, str) or original["title"] != title or row["note"] != url
                or not any(code["stock_code"] == symbol and code["market_code"] == "1"
                           for code in original["codes"])):
            raise ValueError("DISCLOSURE_ROW_UNVERIFIED")
        seen.add(ident)
        categories = {column["column_name"] for column in original["columns"]}
        classification = "REPORT" if categories & REPORT_TYPES else "WATCH_ITEM" if categories & WATCH_TYPES else "OTHER"
        output.append({"id": ident, "symbol": symbol, "published_date": day.isoformat(), "title": title,
                       "categories": sorted(categories), "classification": classification, "source": url,
                       "source_sha256": digest})
    return output


def refresh_disclosures(db, symbol, now, archive, *, send_alerts=False):
    try:
        fetched = fetch_endpoint("fetch_announcements", symbol, out_root=archive, timeout=8)
        # Check the published fetch timestamp after the request finishes.
        records = parse_disclosures(fetched, symbol, datetime.now(now.tzinfo))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {"status": "UNKNOWN", "symbol": symbol, "checked_at": now.isoformat(),
                "reason": "DISCLOSURE_FEED_UNVERIFIED", "recent": []}
    baseline = db.execute("SELECT 1 FROM disclosures WHERE symbol=? LIMIT 1", (symbol,)).fetchone() is None
    new_count = 0
    for row in records:
        cursor = db.execute("INSERT OR IGNORE INTO disclosures (symbol,id,published,record) VALUES (?,?,?,?)",
                            (symbol, row["id"], row["published_date"], encode(row)))
        if not cursor.rowcount or baseline:
            continue
        new_count += 1
        recent = (now.astimezone(CN).date() - date.fromisoformat(row["published_date"])).days <= 3
        if send_alerts and recent and row["classification"] != "OTHER":
            key = sha256(f"disclosure|{symbol}|{row['id']}".encode()).hexdigest()[:32]
            queue(db, key, f"{row['symbol']} {row['published_date']} {row['title']}\n{row['source']}",
                  "DISCLOSURE", now.isoformat(), (now + timedelta(hours=24)).isoformat())
    recent = db.execute("SELECT record FROM disclosures WHERE symbol=? ORDER BY published DESC,id DESC LIMIT 5",
                        (symbol,)).fetchall()
    return {"status": "PASS", "symbol": symbol, "checked_at": now.isoformat(),
            "baseline": baseline, "new_count": new_count, "recent": [json.loads(raw) for raw, in recent]}
