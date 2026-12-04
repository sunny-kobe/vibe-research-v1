"""Watch issuer and fund announcements from verified source records."""
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import mkdtemp
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from v1_1.data_quality import fetch_endpoint

from .calendar import CN
from .state import encode, queue

REPORT_TYPES = {"年报全文", "半年报全文", "一季度报告全文", "三季度报告全文", "年度报告全文", "半年度报告全文"}
WATCH_TYPES = {"回购预案", "回购报告书", "回购实施公告", "回购进展情况", "提供/对外担保公告",
               "股权转让", "签订协议", "业绩预告", "业绩快报", "重大资产重组"}
SSE_FUND_QUERY = "COMMON_PL_JJXX_JJGG_NEW_L"
SSE_FUND_REPORTS = {"季度报告", "中期报告", "年度报告"}
SSE_FUND_WATCH = {"重大关联交易事项", "停复牌", "收益分配", "基金合同终止", "清算", "份额折算"}
SZSE_PDF = r"/disc/disk[0-9]+/finalpage/[0-9-]+/[0-9a-f-]+\.pdf"


def is_fund(symbol):
    return symbol.startswith(("5", "15"))


def disclosure_market(symbol):
    if re.fullmatch(r"[56][0-9]{5}", symbol):
        return "SH"
    if re.fullmatch(r"(?:[03][0-9]|15)[0-9]{4}", symbol):
        return "SZ"
    raise ValueError("DISCLOSURE_SYMBOL_UNSUPPORTED")


def normalize_source(raw, market, symbol):
    payload = json.loads(raw)
    rows = payload["data"]["list"] if market == "SH" else payload["data"]
    result = {}
    for row in rows:
        if market == "SH":
            key = row["art_code"]
            if not re.fullmatch(r"AN\d{18}", key):
                raise ValueError("DISCLOSURE_ROW_UNVERIFIED")
            day, url = row["notice_date"][:10], f"https://pdf.dfcfw.com/pdf/H2_{key}_1.pdf"
            matched = any(code["stock_code"] == symbol and code["market_code"] == "1" for code in row["codes"])
            categories = {column["column_name"] for column in row["columns"]}
        else:
            key = row["attachPath"]
            if not re.fullmatch(SZSE_PDF, key, flags=re.I):
                raise ValueError("DISCLOSURE_ROW_UNVERIFIED")
            day, url = row["publishTime"][:10], "https://disc.static.szse.cn/download" + key
            matched = symbol in row["secCode"] and row["attachFormat"] == "PDF"
            categories = set()
        if key in result or not matched:
            raise ValueError("DISCLOSURE_ROW_UNVERIFIED")
        result[key] = day, row["title"], url, categories
    return result


def disclosure_record(ident, symbol, day, title, url, digest, categories, report, watch, basis):
    classification = "REPORT" if report else "WATCH_ITEM" if watch else "OTHER"
    return {"id": ident, "symbol": symbol, "published_date": day.isoformat(), "title": title,
            "categories": sorted(categories), "classification": classification,
            "classification_basis": basis, "source": url, "source_sha256": digest}


def parse_disclosures(result, symbol, now):
    market = disclosure_market(symbol)
    expected_source = "eastmoney" if market == "SH" else "szse"
    envelope = result["envelope"]
    pulled = datetime.fromisoformat(envelope["fetched_at"])
    if (envelope.get("status") != "ok" or envelope.get("symbol") != symbol
            or envelope.get("market") != market or envelope.get("primary_source") != expected_source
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
    source = normalize_source(raw, market, symbol)
    disclosure_date = now.astimezone(CN).date()
    digest = sha256(raw).hexdigest()
    output = []
    seen = set()
    for row in items:
        ident = row["record_key"]
        published, original_title, url, categories = source[ident]
        day = date.fromisoformat(row["period"])
        title = row["value"]
        if (ident in seen or row.get("field") != "announcement_title" or row.get("symbol") != symbol
                or day > disclosure_date or published != day.isoformat()
                or title != original_title or row["note"] != url):
            raise ValueError("DISCLOSURE_ROW_UNVERIFIED")
        seen.add(ident)
        if market == "SZ":
            report = re.search(r"(?:年度|半年度|第一季度|第三季度)报告(?:全文)?$", title)
            watch = re.search(r"回购公司A股股份|重大资产重组|业绩预告|业绩快报", title)
        else:
            report, watch = categories & REPORT_TYPES, categories & WATCH_TYPES
        output.append(disclosure_record(ident, symbol, day, title, url, digest, categories, report, watch,
                                        "SOURCE_CATEGORY" if market == "SH" else "TITLE_RULE"))
    return output


def parse_fund_disclosures(raw, symbol, now):
    market = disclosure_market(symbol)
    if not is_fund(symbol):
        raise ValueError("DISCLOSURE_SYMBOL_UNSUPPORTED")
    payload = json.loads(raw)
    shanghai = market == "SH"
    if shanghai and (payload.get("sqlId") != SSE_FUND_QUERY or payload.get("actionErrors") != []):
        raise ValueError("DISCLOSURE_FEED_UNVERIFIED")
    rows = payload.get("result" if shanghai else "data")
    if not isinstance(rows, list) or not rows:
        raise ValueError("DISCLOSURE_ROW_UNVERIFIED")
    digest = sha256(raw).hexdigest()
    today = now.astimezone(CN).date()
    seen = set()
    records = []
    for row in rows:
        if shanghai:
            date_text, title, key = row["SSEDATE"], row["TITLE"], row["URL"]
            category = row["ORG_BULLETIN_TYPE_DESC"]
            category_valid = isinstance(category, str) and bool(category.strip())
            path = rf"/disclosure/fund/announcement/c/new/{re.escape(date_text)}/{symbol}_{date_text.replace('-', '')}_[A-Za-z0-9]+\.pdf"
            matched = row["SECURITY_CODE"] == symbol and category_valid and re.fullmatch(path, key)
            categories = {category}
            report = category in SSE_FUND_REPORTS
            watch = category in SSE_FUND_WATCH
            url, basis = "https://www.sse.com.cn" + key, "SOURCE_CATEGORY"
        else:
            date_text, title, key = row["publishTime"][:10], row["title"], row["attachPath"]
            matched = (row["secCode"] == [symbol] and row["attachFormat"] == "PDF"
                       and re.fullmatch(SZSE_PDF, key, flags=re.I) and key.split("/")[4] == date_text)
            categories = set()
            report = isinstance(title, str) and re.search(r"(?:第[1-4一二三四]季度|中期|半年度|年度)报告$", title)
            watch = isinstance(title, str) and re.search(r"停复牌|停牌|复牌|收益分配|份额折算|基金合同终止|基金财产清算", title)
            url, basis = "https://disc.static.szse.cn/download" + key, "TITLE_RULE"
        day = date.fromisoformat(date_text)
        if (not matched or day.isoformat() != date_text or day > today or key in seen
                or not isinstance(title, str) or not title.strip()):
            raise ValueError("DISCLOSURE_ROW_UNVERIFIED")
        seen.add(key)
        records.append(disclosure_record(key, symbol, day, title, url, digest, categories, report, watch, basis))
    return records


def fetch_fund_disclosures(symbol, archive):
    market = disclosure_market(symbol)
    headers = {"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"}
    if market == "SH":
        params = {"sqlId": SSE_FUND_QUERY, "SECURITY_CODE": symbol, "isPagination": "true",
                  "pageHelp.pageSize": 25, "pageHelp.pageNo": 1, "pageHelp.beginPage": 1,
                  "pageHelp.endPage": 1, "pageHelp.cacheSize": 1, "type": "inParams", "DATE_DESC": 1}
        url = "https://query.sse.com.cn/commonQuery.do?" + urlencode(params)
        headers["Referer"] = "https://www.sse.com.cn/"
        request = Request(url, headers=headers)
    else:
        url = "https://www.szse.cn/api/disc/announcement/annList"
        headers.update({"Referer": "https://www.szse.cn/disclosure/fund/notice/index.html",
                        "Content-Type": "application/json"})
        body = json.dumps({"channelCode": ["fundinfoNotice_disc"], "pageSize": 30,
                           "pageNum": 1, "stock": [symbol]}).encode()
        request = Request(url, headers=headers, data=body)
    with urlopen(request, timeout=8) as response:
        raw = response.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("DISCLOSURE_FEED_UNVERIFIED")
    archive.mkdir(parents=True, exist_ok=True)
    (Path(mkdtemp(prefix="request-", dir=archive)) / "source.json").write_bytes(raw)
    return raw


def refresh_disclosures(db, symbol, now, archive, *, send_alerts=False):
    try:
        if is_fund(symbol):
            raw = fetch_fund_disclosures(symbol, archive)
            records = parse_fund_disclosures(raw, symbol, datetime.now(now.tzinfo))
        else:
            fetched = fetch_endpoint("fetch_announcements", symbol, out_root=archive, timeout=8)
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
