"""Read point-in-time fund holdings from public disclosures."""
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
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
    """Read the selected, manually checked quarterly tables, in NAV percent."""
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
        yield FundHoldings(symbol, as_of, filed, record["source"], record["source_sha256"],
                           "QUARTERLY_TOP10", holdings, {})
