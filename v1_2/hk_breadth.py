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

from .calendar import HK, phase, previous_trading_day, sessions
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


def member_quotes(raw, members):
    quotes = {}
    for symbol, line in QUOTE_LINE.findall(raw):
        if symbol not in members:
            continue
        if symbol in quotes:
            raise ValueError(f"HK_MEMBER_DUPLICATE:{symbol}")
        fields = line.split("~")
        if fields[0] != "100" or fields[2] != symbol[2:] or fields[75] != "HKD":
            raise ValueError(f"HK_MEMBER_IDENTITY:{symbol}")
        stamp = datetime.strptime(fields[30], "%Y/%m/%d %H:%M:%S").replace(tzinfo=HK)
        try:
            price, reference, change = map(Decimal, (fields[3], fields[4], fields[32]))
        except InvalidOperation as exc:
            raise ValueError(f"HK_MEMBER_NUMERIC:{symbol}") from exc
        if (not all(value.is_finite() for value in (price, reference, change)) or min(price, reference) <= 0
                or abs((price / reference - 1) * 100 - change) > Decimal(".015")):
            raise ValueError(f"HK_MEMBER_NUMERIC:{symbol}")
        quotes[symbol] = stamp, price, reference, change
    if not members or set(quotes) != set(members):
        raise ValueError(f"HK_MEMBER_COVERAGE:{len(quotes)}/{len(members)}")
    return quotes


def count_breadth(changes, timestamps):
    advancing = sum(change > 0 for change in changes)
    declining = sum(change < 0 for change in changes)
    return {"advancing": advancing, "declining": declining, "unchanged": len(changes) - advancing - declining,
            "total": len(changes), "first_quote_at": min(timestamps).isoformat(),
            "last_quote_at": max(timestamps).isoformat()}


def closing_breadth(raw, members, close_at, observed_at):
    timestamps, changes = [], []
    for symbol, (stamp, close, _, change) in member_quotes(raw, members).items():
        if not close_at <= stamp <= min(observed_at, close_at + CLOSE_WINDOW):
            raise ValueError(f"HK_CLOSE_TIMESTAMP:{symbol}")
        expected_close, expected_change, _ = members[symbol]
        if (close != expected_close or abs(change - expected_change) > Decimal(".01")
                or (change > 0, change < 0) != (expected_change > 0, expected_change < 0)):
            raise ValueError(f"HK_CLOSE_REPORT_MISMATCH:{symbol}")
        timestamps.append(stamp)
        changes.append(expected_change)
    return count_breadth(changes, timestamps)


def fetch_live_roster(day, capture):
    raw = read(REPORTS_URL)
    capture(raw.decode())
    source = report_url(raw, day)
    pdf = read(source)
    audit = json.dumps({"source": source, "pdf_base64": b64encode(pdf).decode("ascii")})
    capture(audit)
    try:
        members = parse_constituents(pdf, day)
    except (PyPdfError, InvalidOperation) as exc:
        raise ValueError("HSIDI_CONSTITUENT_REPORT_INVALID") from exc
    return {"date": day.isoformat(), "source": source, "sha256": sha256(pdf).hexdigest(),
            "members": members}, audit


def fetch_live_members(roster, capture):
    source = QUOTE_URL + ",".join(sorted(roster["members"]))
    raw = read(source).decode("gb18030")
    capture(raw)
    return (source, member_quotes(raw, roster["members"])), raw


def live_breadth(snapshot, roster, cutoff, now, max_age, previous):
    source, quotes = snapshot
    if phase(now, "HK") != "IN_SESSION":
        raise ValueError("HK_CONTINUOUS_SESSION_REQUIRED")
    timestamps, changes = [], []
    earliest = max(cutoff, now - timedelta(seconds=max_age))
    next_window = cutoff + timedelta(minutes=5)
    for symbol, (stamp, price, reference, _) in quotes.items():
        if not earliest <= stamp <= now or stamp >= next_window or phase(stamp, "HK") != "IN_SESSION":
            raise ValueError(f"HK_LIVE_TIMESTAMP:{symbol}")
        if reference != roster["members"][symbol][0]:
            raise ValueError(f"HK_LIVE_REFERENCE_MISMATCH:{symbol}")
        timestamps.append(stamp)
        changes.append(price - reference)
    result = count_breadth(changes, timestamps)
    baseline = None
    target = (cutoff.astimezone(HK) - timedelta(minutes=5)).isoformat()
    if previous.get("status") == "PASS" and previous.get("roster_sha256") == roster["sha256"]:
        if previous["bar_end"] == target and datetime.fromisoformat(previous["last_quote_at"]) < cutoff:
            baseline = previous["advancing"]
        elif previous["bar_end"] == cutoff.astimezone(HK).isoformat():
            baseline = previous["previous_advancing"]
    return result | {"status": "PASS", "as_of": result["first_quote_at"],
                     "bar_end": cutoff.astimezone(HK).isoformat(), "source_ref": source,
                     "roster_date": roster["date"], "roster_source": roster["source"],
                     "roster_sha256": roster["sha256"], "previous_advancing": baseline,
                     "improving": result["advancing"] > baseline if baseline is not None else None}


def compare_close_breadth(current, previous):
    if current.keys() != previous.keys():
        return {"status": "UNKNOWN", "reason": "HK_CLOSE_COHORT_CHANGED"}
    advancing = sum(row[1] > 0 for row in current.values())
    declining = sum(row[1] < 0 for row in current.values())
    previous_advancing = sum(row[1] > 0 for row in previous.values())
    return {"status": "PASS", "previous_advancing": previous_advancing,
            "improving": advancing > previous_advancing and advancing > declining}


def close_comparison(metadata, current, day, now, attempts):
    raw = None
    try:
        prior = previous_trading_day(day, "HK")
        source = report_url(metadata, prior)
        pdf = read(source)
        raw = b64encode(pdf).decode("ascii")
        previous = parse_constituents(pdf, prior)
        result = compare_close_breadth(current, previous) | {
            "previous_date": prior.isoformat(), "previous_source": source,
            "previous_sha256": sha256(pdf).hexdigest(),
        }
    except (OSError, PyPdfError, ValueError, IndexError, KeyError, TypeError, InvalidOperation) as exc:
        result = {"status": "UNKNOWN", "reason": f"HK_PREVIOUS_CLOSE_REPORT:{exc}"}
    attempts.append({"scope": "hk:hsidi_previous_members", "source": "hsi-official", "at": now.isoformat(),
                     "status": "PASS" if result["status"] == "PASS" else "FAIL",
                     "reason": result.get("reason"), "raw": raw})
    return result


def fetch_close_breadth(day, now, attempts):
    """Return only quote-confirmed breadth for a completed Hong Kong session."""
    result = {"status": "UNKNOWN", "index": "HSIDI", "date": day.isoformat()}
    periods = sessions(day, "HK")
    if not periods or now < datetime.combine(day, periods[-1][1], HK) + CLOSE_WINDOW:
        return result | {"reason": "HK_SESSION_CLOSE_PENDING"}
    close_at = datetime.combine(day, periods[-1][1], HK)
    scope, source, raw = "hk:hsidi_reports", "hsi-official", None
    try:
        metadata = raw = read(REPORTS_URL).decode()
        pdf_url = report_url(metadata, day)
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
    comparison = close_comparison(metadata, members, day, now, attempts)
    return result | checked | {"status": "PASS", "constituent_source": pdf_url,
                               "constituent_sha256": digest, "quote_source": quote_url,
                               "comparison": comparison}
