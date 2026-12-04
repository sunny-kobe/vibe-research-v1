"""Reconcile transcribed quarterly figures to a research snapshot."""
from datetime import date
from hashlib import sha256
import json
from urllib.parse import urlsplit

from .accounts import amount, unique_object

CAPEX_FIELD = "capital_expenditure_cum"
CAPEX_PAGE = "capital_expenditure_page"

OFFICIAL_HOSTS = {"www1.hkexnews.hk", "static.sse.com.cn", "static.cninfo.com.cn",
                  "dataclouds.cninfo.com.cn", "disc.static.szse.cn"}


def tie_issuer_reports(path, symbol, periods, expected, day):
    manifest = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
    if (type(manifest.get("version")) is not int or manifest["version"] != 1
            or manifest["symbol"] != symbol or manifest["basis"] != "CONSOLIDATED_YTD_CNY"):
        raise ValueError("ISSUER_REPORT_SCOPE_MISMATCH")
    reports = manifest["reports"]
    by_period = {row["period"]: row for row in reports}
    if len(reports) != 2 or set(by_period) != set(periods):
        raise ValueError("ISSUER_REPORT_PERIOD_MISMATCH")

    cash, capex, references = [], [], []
    capex_requested = False
    directory = path.parent.resolve()
    for period, earnings in zip(periods, expected, strict=True):
        row = by_period[period]
        publication = date.fromisoformat(row["publication_date"])
        source = urlsplit(row["source"])
        if (not date.fromisoformat(period) <= publication <= day
                or source.scheme != "https" or source.netloc not in OFFICIAL_HOSTS
                or not source.path.endswith(".pdf")):
            raise ValueError("ISSUER_REPORT_PROVENANCE_INVALID")
        pdf = (directory / row["file"]).resolve()
        if not pdf.is_relative_to(directory):
            raise ValueError("ISSUER_REPORT_FILE_OUTSIDE_ARCHIVE")
        raw = pdf.read_bytes()
        digest = sha256(raw).hexdigest()
        if not raw.startswith(b"%PDF-") or digest != row["sha256"]:
            raise ValueError("ISSUER_REPORT_FINGERPRINT_MISMATCH")
        pages = row["summary_page"], row["cash_flow_page"]
        if any(type(page) is not int or page < 1 for page in pages):
            raise ValueError("ISSUER_REPORT_PAGE_INVALID")
        if any(amount(row["values"][field]) != value for field, value in earnings.items()):
            raise ValueError("ISSUER_REPORT_FINANCIAL_MISMATCH")
        values = row["values"]
        cash.append(amount(values["operating_cash_flow_cum"]))
        capex_requested |= CAPEX_FIELD in values or CAPEX_PAGE in row
        capex_page = row.get(CAPEX_PAGE)
        try:
            expenditure = amount(values[CAPEX_FIELD])
            if expenditure < 0 or type(capex_page) is not int or capex_page < 1:
                raise ValueError("ISSUER_REPORT_CAPEX_INVALID")
        except (KeyError, ValueError):
            capex.append(None)
        else:
            capex.append(expenditure)
            pages = (*pages, capex_page)
        page_list = "、".join(str(page) for page in sorted(set(pages)))
        references.append(f"发行人季报 {row['source']} PDF 第 {page_list} 页 SHA-256 {digest}")
    current, previous = cash
    result = {"current": current, "previous": previous,
              "growth": current / previous - 1 if previous > 0 else None,
              "sources": references}
    if capex_requested:
        result["cash_after_capex"] = None
        current_capex, previous_capex = capex
        if current_capex is not None and previous_capex is not None:
            current_cash = current - current_capex
            previous_cash = previous - previous_capex
            result["cash_after_capex"] = {
                "current_capex": current_capex, "previous_capex": previous_capex,
                "current": current_cash, "previous": previous_cash,
                "growth": current_cash / previous_cash - 1 if previous_cash > 0 else None,
            }
    return result
