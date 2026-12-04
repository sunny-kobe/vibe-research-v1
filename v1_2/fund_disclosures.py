"""Read point-in-time fund holdings from public disclosures."""
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
from io import StringIO
from pathlib import Path
import re
from xml.etree import ElementTree

from .accounts import amount, unique_object

SEC_SERIES = {"VOO": ("36405", "S000002839"), "QQQM": ("1378872", "S000069448")}
CATALOG = Path(__file__).with_name("fund-disclosures.json")
LEI = re.compile(r"[A-Z0-9]{18}[0-9]{2}")
NPORT_NS = "{http://www.sec.gov/edgar/nport}"


@dataclass(frozen=True)
class Holding:
    name: str
    issuer: str | None
    security: str | None
    weight: Decimal
    country: str | None


@dataclass(frozen=True)
class FundHoldings:
    symbol: str
    as_of: date
    filed: date
    source: str
    sha256: str | None
    coverage: str
    holdings: tuple[Holding, ...]
    excluded: dict
    stock_weight: Decimal | None = None
    stock_total_pages: tuple[int, int] | None = None
    sector_totals: dict | None = None


def parse_nport(symbol, raw):
    """Parse the SEC complete submission and retain the filing-availability date."""
    cik, series = SEC_SERIES[symbol]
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("NPORT_DOCUMENT_TOO_LARGE")
    header = raw.split(b"<DOCUMENT>", 1)[0]
    accession = re.search(rb"<SEC-DOCUMENT>(\d{10}-\d{2}-\d{6})\.txt", header)
    accepted = re.search(rb"<ACCEPTANCE-DATETIME>(\d{14})", header)
    documents = raw.split(b"<DOCUMENT>")[1:]
    xml = [re.search(rb"<XML>\s*(.*?)\s*</XML>", doc, re.DOTALL)
           for doc in documents if re.match(rb"\s*<TYPE>NPORT-P(?:/A)?\s", doc)]
    if not accession or not accepted or len(xml) != 1 or xml[0] is None:
        raise ValueError("NPORT_SUBMISSION_HEADER_OR_XML_MISSING")
    body = xml[0][1]
    if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
        raise ValueError("NPORT_XML_DECLARATION_UNSUPPORTED")
    root = ElementTree.fromstring(body)
    ns = {"n": NPORT_NS[1:-1]}
    data = root.find("n:formData", ns)
    if root.tag != NPORT_NS + "edgarSubmission" or data is None:
        raise ValueError("NPORT_XML_INVALID")
    if data.findtext("n:genInfo/n:regCik", "", ns).lstrip("0") != cik or (
            data.findtext("n:genInfo/n:seriesId", "", ns) != series):
        raise ValueError("NPORT_IDENTITY_MISMATCH")
    period = date.fromisoformat(data.findtext("n:genInfo/n:repPdDate", "", ns))
    filed = datetime.strptime(accepted[1].decode(), "%Y%m%d%H%M%S").date()
    if filed < period:
        raise ValueError("NPORT_FILING_DATE_INVALID")
    nav = amount(data.findtext("n:fundInfo/n:netAssets", "", ns))
    if nav <= 0:
        raise ValueError("NPORT_NAV_INVALID")

    holdings, excluded = [], Counter()
    for row in data.findall("n:invstOrSecs/n:invstOrSec", ns):
        asset = row.findtext("n:assetCat", "", ns)
        payoff = row.findtext("n:payoffProfile", "", ns)
        if asset != "EC" or payoff != "Long":
            excluded[asset if asset != "EC" else "EC_NON_LONG"] += 1
            continue
        weight = amount(row.findtext("n:pctVal", "", ns)) / 100
        value = amount(row.findtext("n:valUSD", "", ns))
        if weight < 0 or value < 0 or abs(weight - value / nav) > Decimal("0.00000001"):
            raise ValueError("NPORT_WEIGHT_MISMATCH")
        if not weight:
            continue
        lei = row.findtext("n:lei", "", ns)
        cusip = row.findtext("n:cusip", "", ns)
        country = row.findtext("n:invCountry", "", ns)
        holdings.append(Holding(
            row.findtext("n:name", "", ns),
            f"LEI:{lei}" if LEI.fullmatch(lei) else None,
            cusip if re.fullmatch(r"[A-Z0-9]{9}", cusip) else None,
            weight,
            country if re.fullmatch(r"[A-Z]{2}", country) else None,
        ))
    if not holdings:
        raise ValueError("NPORT_NO_LONG_COMMON_EQUITY")
    if sum(row.weight for row in holdings) > 1:
        raise ValueError("NPORT_EQUITY_OVER_NAV")
    number = accession[1].decode()
    source = f"https://www.sec.gov/Archives/edgar/data/{cik}/{number.replace('-', '')}/{number}.txt"
    return FundHoldings(symbol, period, filed, source, sha256(raw).hexdigest(), "NPORT_LONG_COMMON",
                        tuple(holdings), dict(excluded))


def load_reviewed_holdings():
    """Read reviewed quarterly and semiannual holdings with publication dates."""
    catalog = json.loads(CATALOG.read_bytes(), object_pairs_hook=unique_object)
    for symbol, record in catalog["cn_quarterly_top10"].items():
        rows = record["positions"]
        market = record.get("market", "CN")
        pattern = {"CN": r"CN:[0-9]{6}", "HK": r"HK:[0-9]{5}"}.get(market)
        if pattern is None:
            raise ValueError("INVALID_REVIEWED_FUND_DISCLOSURE")
        holdings = tuple(Holding(name, f"{market}:{code}", None, amount(weight) / 100, market)
                         for code, (name, weight) in rows.items())
        as_of, filed = date.fromisoformat(record["as_of"]), date.fromisoformat(record["published"])
        if not 1 <= len(holdings) <= 10 or as_of > filed or any(
            not re.fullmatch(pattern, row.issuer) or not 0 < row.weight <= 1
            for row in holdings
        ) or sum(row.weight for row in holdings) > 1:
            raise ValueError("INVALID_REVIEWED_FUND_DISCLOSURE")
        stock_weight = None
        stock_pages = None
        if "stock_total_cny" in record:
            nav = amount(record["nav_cny"])
            stocks = amount(record["stock_total_cny"])
            stock_pages = record["nav_page"], record["stock_total_page"]
            if not 0 < stocks <= nav or any(type(page) is not int or page < 1 for page in stock_pages):
                raise ValueError("INVALID_REVIEWED_FUND_STOCK_TOTAL")
            stock_weight = stocks / nav
            # The published top-ten weights are rounded to two decimal places.
            if sum(row.weight for row in holdings) > stock_weight + Decimal(".00005") * len(holdings):
                raise ValueError("REVIEWED_HOLDINGS_EXCEED_STOCK_TOTAL")
        sector_totals = None
        if "sector_totals" in record:
            sector = record["sector_totals"]
            values = {key: amount(value) for key, value in sector["values_cny"].items()}
            if (stock_weight is None or sector["taxonomy"] not in {"CSRC", "BICS"}
                    or not values or min(values.values()) <= 0
                    or any(type(page) is not int or page < 1 for page in sector["page_numbers"])):
                raise ValueError("INVALID_FUND_SECTOR_TOTALS")
            sector_totals = {"taxonomy": sector["taxonomy"], "page_numbers": sector["page_numbers"],
                             "status": "RECONCILED" if sum(values.values()) <= stocks else "STOCK_TOTAL_MISMATCH",
                             "difference_from_stock_total_cny": stocks - sum(values.values()),
                             "weights": {key: value / nav for key, value in values.items()}}
        yield FundHoldings(symbol, as_of, filed, record["source"], record["source_sha256"],
                           "QUARTERLY_TOP10", holdings, {}, stock_weight, stock_pages, sector_totals)
    yield from load_semiannual_holdings(catalog["cn_semiannual_full"])


def load_semiannual_holdings(manifest):
    raw = CATALOG.with_name("fund-holdings-2026h1.csv").read_bytes()
    if sha256(raw).hexdigest() != manifest["csv_sha256"]:
        raise ValueError("SEMIANNUAL_HOLDINGS_FINGERPRINT_MISMATCH")
    reports = manifest["funds"]
    positions = defaultdict(dict)
    for row in csv.DictReader(StringIO(raw.decode("utf-8"))):
        symbol, security = row["fund"], row["security"]
        market = reports[symbol]["market"]
        length = {"CN": 6, "HK": 5}[market]
        value = amount(row["fair_value_cny"])
        if (not re.fullmatch(rf"[0-9]{{{length}}}", security) or security in positions[symbol]
                or not row["name"].strip() or value <= 0):
            raise ValueError("INVALID_SEMIANNUAL_HOLDINGS_ROW")
        positions[symbol][security] = row["name"], value
    as_of = date.fromisoformat(manifest["as_of"])
    for symbol, report in reports.items():
        market = report["market"]
        rows = positions[symbol]
        filed = date.fromisoformat(report["published"])
        nav = amount(report["nav_cny"])
        equity = sum(value for _, value in rows.values())
        if (not rows or len(rows) != report["rows"] or filed < as_of or not 0 < equity <= nav
                or equity != amount(report["stock_total_cny"])):
            raise ValueError("SEMIANNUAL_HOLDINGS_TOTAL_MISMATCH")
        holdings = tuple(Holding(name, f"{market}:{security}", None, value / nav, market)
                         for security, (name, value) in rows.items())
        yield FundHoldings(symbol, as_of, filed, report["source"], report["source_sha256"],
                           "SEMIANNUAL_ALL_DISCLOSED_EQUITY", holdings, {}, equity / nav)
