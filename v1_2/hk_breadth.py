"""Cross-check the HSIDI closing breadth against every disclosed member."""
from base64 import b64encode
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
import json
import re
from urllib.parse import urlencode

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .calendar import HK, sessions
from .hk_sources import HSIDI_VALUES_URL
from .market import QUOTE_LINE, read

HSI_API = HSIDI_VALUES_URL.split("product-data/")[0]
REPORTS_URL = HSI_API + "product-data/pub/series/metadata/v2?data=dailyReport&seriesCode=hsidi"
REPORT_PATH = re.compile(r"/public-website/webapp/contents/en/indexes/report/hsidi/con_[0-9]{1,2}[A-Za-z]{3}[0-9]{2}\.pdf")
ROW_START = re.compile(r"(\d{8}) Hang Seng Innovative Drug Index ")
ROW_FIELDS = re.compile(r" (\d{4,5})\.HK .*? Hong Kong .*? HKD ([0-9.]+) (-?[0-9.]+) -?[0-9.]+ ([0-9.]+)$")
QUOTE_URL = "https://qt.gtimg.cn/q="
CLOSE_WINDOW = timedelta(minutes=15)


def report_url(raw, day):
    series = [row for row in json.loads(raw) if row["seriesCode"] == "hsidi"]
    report, = [entry for row in series for group in row["reportList"] if group["reportType"] == "con-pdf-1"
               for entry in group["reportDate"] if entry["date"] == day.isoformat()]
    path = report["url"]
    if not REPORT_PATH.fullmatch(path):
        raise ValueError("HSIDI_CONSTITUENT_REPORT_PATH")
    return HSI_API + "content/gcs/download?" + urlencode({"resource": path})


def parse_constituents(pdf, day):
    if not pdf.startswith(b"%PDF-"):
        raise ValueError("HSIDI_CONSTITUENT_REPORT_NOT_PDF")
    contents = " ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
    contents = " ".join(contents.replace("‑", "-").replace("−", "-").split())
    slices = list(ROW_START.finditer(contents))
    members = {}
    for i, match in enumerate(slices):
        end = slices[i + 1].start() if i + 1 < len(slices) else len(contents)
        # Page footer and repeated table headers can follow the final row on a page.
        row = re.split(r"\s+(?:Page \d|交易日 |交易日 |Trade Date )", contents[match.end():end], maxsplit=1)[0]
        fields = ROW_FIELDS.search(" " + row.strip())
        if fields is None or match[1] != day.strftime("%Y%m%d"):
            raise ValueError("HSIDI_CONSTITUENT_REPORT_ROW")
        code, close, change, weight = fields.groups()
        symbol = "hk" + code.zfill(5)
        if symbol in members or Decimal(close) <= 0 or Decimal(weight) <= 0:
            raise ValueError("HSIDI_CONSTITUENT_REPORT_ROW")
        members[symbol] = (Decimal(close), Decimal(change), Decimal(weight))
    # Report rounds each published weight to two decimal places.
    if not members or abs(sum(row[2] for row in members.values()) - 100) > Decimal(".005") * len(members):
        raise ValueError("HSIDI_CONSTITUENT_WEIGHT_COVERAGE")
    return members


def closing_breadth(raw, members, close_at, observed_at):
    timestamps, changes = {}, {}
    for symbol, line in QUOTE_LINE.findall(raw):
        if symbol not in members:
            continue
        if symbol in timestamps:
            raise ValueError(f"HK_CLOSE_DUPLICATE:{symbol}")
        fields = line.split("~")
        if fields[0] != "100" or fields[2] != symbol[2:] or fields[75] != "HKD":
            raise ValueError(f"HK_CLOSE_IDENTITY:{symbol}")
        stamp = datetime.strptime(fields[30], "%Y/%m/%d %H:%M:%S").replace(tzinfo=HK)
        if not close_at <= stamp <= min(observed_at, close_at + CLOSE_WINDOW):
            raise ValueError(f"HK_CLOSE_TIMESTAMP:{symbol}")
        close, reference, change = map(Decimal, (fields[3], fields[4], fields[32]))
        expected_close, expected_change, _ = members[symbol]
        if (not all(value.is_finite() for value in (close, reference, change)) or reference <= 0
                or close != expected_close or abs(change - expected_change) > Decimal(".01")
                or (change > 0, change < 0) != (expected_change > 0, expected_change < 0)
                or abs((close / reference - 1) * 100 - change) > Decimal(".015")):
            raise ValueError(f"HK_CLOSE_REPORT_MISMATCH:{symbol}")
        timestamps[symbol], changes[symbol] = stamp, expected_change
    if set(timestamps) != set(members):
        raise ValueError(f"HK_CLOSE_MEMBER_COVERAGE:{len(timestamps)}/{len(members)}")
    advancing = sum(change > 0 for change in changes.values())
    declining = sum(change < 0 for change in changes.values())
    return {"advancing": advancing, "declining": declining, "unchanged": len(changes) - advancing - declining,
            "total": len(changes), "first_quote_at": min(timestamps.values()).isoformat(),
            "last_quote_at": max(timestamps.values()).isoformat()}


def fetch_close_breadth(day, now, attempts):
    """Return only quote-confirmed breadth for a completed Hong Kong session."""
    result = {"status": "UNKNOWN", "index": "HSIDI", "date": day.isoformat()}
    periods = sessions(day, "HK")
    if not periods or now < datetime.combine(day, periods[-1][1], HK) + CLOSE_WINDOW:
        return result | {"reason": "HK_SESSION_CLOSE_PENDING"}
    close_at = datetime.combine(day, periods[-1][1], HK)
    scope, source, raw = "hk:hsidi_reports", "hsi-official", None
    try:
        raw = read(REPORTS_URL).decode()
        pdf_url = report_url(raw, day)
        attempts.append({"scope": scope, "source": source, "at": now.isoformat(),
                         "status": "PASS", "reason": None, "raw": raw})
        scope, raw = "hk:hsidi_members", None
        pdf = read(pdf_url)
        digest = sha256(pdf).hexdigest()
        raw = b64encode(pdf).decode("ascii")
        members = parse_constituents(pdf, day)
        attempts.append({"scope": scope, "source": source, "at": now.isoformat(),
                         "status": "PASS", "reason": None, "raw": raw})
        scope, source, raw = "hk:hsidi_close_quotes", "tencent", None
        quote_url = QUOTE_URL + ",".join(sorted(members))
        raw = read(quote_url).decode("gb18030")
        checked = closing_breadth(raw, members, close_at, datetime.now(HK))
        attempts.append({"scope": scope, "source": source, "at": now.isoformat(),
                         "status": "PASS", "reason": None, "raw": raw})
    except (OSError, PyPdfError, ValueError, IndexError, KeyError, TypeError, InvalidOperation) as exc:
        reason = f"{scope}:{exc}"
        attempts.append({"scope": scope, "source": source, "at": now.isoformat(),
                         "status": "FAIL", "reason": reason, "raw": raw})
        return result | {"reason": reason}
    return result | checked | {"status": "PASS", "constituent_source": pdf_url,
                               "constituent_sha256": digest, "quote_source": quote_url}
