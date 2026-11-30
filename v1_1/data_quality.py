"""统一金融数据质量对象与端点验证。

取数仍由 Vibe-Research 原版注册表和 fetch_endpoint.py 执行。这里负责把
端点信封转换成可审计对象，并对时间、数值和缺口做最小校验。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
PRODUCT_ROOT = ROOT / "installed" / "VibeResearch-2.2.8-mac-arm64"
PYTHON = PRODUCT_ROOT / "runtime" / "python" / "bin" / "python"
FETCH_SCRIPT = PRODUCT_ROOT / ".agents" / "skills" / "data-access" / "scripts" / "fetch_endpoint.py"


@dataclass
class QualityRecord:
    symbol: str
    market: str
    instrument_type: str
    field: str
    value: Any
    currency: str | None
    unit: str | None
    source: str | None
    raw_quote_time: str | None
    quote_time: str | None
    fetched_at: str | None
    latency_seconds: float | None
    timezone: str | None
    market_session: str
    frequency: str | None
    adjustment: str | None
    freshness: str
    endpoint_status: str
    field_status: str
    # Backward-compatible alias used by the V1.1 report shape.
    validation_status: str
    raw_data_reference: str | None
    validation_messages: list[str]


def _tz(market: str) -> str:
    return {"CN": "Asia/Shanghai", "US": "America/New_York", "HK": "Asia/Hong_Kong"}.get(market, "unknown")


def _bare_symbol(symbol: str) -> str:
    value = str(symbol or "").upper().replace("SH", "", 1) if str(symbol or "").upper().startswith("SH") else str(symbol or "").upper()
    value = value.replace("SZ", "", 1) if value.startswith("SZ") else value
    return value.split(".", 1)[0]


def _instrument_type(symbol: str, endpoint: str, note: str = "") -> str:
    raw = _bare_symbol(symbol)
    text = f"{note} {symbol}".lower()
    if raw.startswith(("110", "111", "113", "118", "123", "127", "128")):
        return "convertible_bond"
    if raw.startswith(("000", "399")) and (raw.startswith("399") or "指数" in text or "index" in text):
        return "index"
    if raw.startswith(("15", "16", "50", "51", "52", "53", "56", "58")) or "etf" in text:
        return "etf"
    if raw.isdigit() and len(raw) == 6:
        return "stock"
    if any(x in text for x in ("etf", "exchange traded")):
        return "etf"
    if endpoint.startswith("index_") or "index" in endpoint:
        return "index"
    return "public_security"


def _endpoint_status(status: str) -> str:
    return {"ok": "PASS", "partial": "PARTIAL", "failed": "FAIL"}.get(status, "UNKNOWN")


def parse_quote_time(raw: Any, market: str) -> tuple[str | None, str | None]:
    """Return raw timestamp and an ISO-8601 timestamp with market timezone."""
    if raw is None:
        return None, None
    value = str(raw).strip()
    if not value:
        return None, None
    zone_name = _tz(market)
    if zone_name == "unknown":
        return value, None
    zone = ZoneInfo(zone_name)
    try:
        if value.isdigit() and len(value) == 14:
            parsed = datetime.strptime(value, "%Y%m%d%H%M%S").replace(tzinfo=zone)
        elif value.isdigit() and len(value) == 8:
            return value, None
        else:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=zone)
            else:
                parsed = parsed.astimezone(zone)
        return value, parsed.isoformat()
    except ValueError:
        return value, None


def _session(quote_time: str | None, market: str, fallback: str | None = None) -> str:
    if quote_time is None:
        return str(fallback or "UNKNOWN").upper()
    try:
        local = datetime.fromisoformat(quote_time).timetz().replace(tzinfo=None)
    except ValueError:
        return "UNKNOWN"
    if market == "CN":
        if time(9, 30) <= local < time(11, 30) or time(13) <= local <= time(15):
            return "IN_SESSION"
        return "PRE_OPEN" if local < time(9, 30) else "CLOSED"
    if market == "HK":
        if time(9, 30) <= local < time(12) or time(13) <= local <= time(16):
            return "IN_SESSION"
        return "PRE_OPEN" if local < time(9, 30) else "CLOSED"
    if market == "US":
        if time(9, 30) <= local <= time(16):
            return "IN_SESSION"
        if time(4) <= local < time(9, 30):
            return "PRE_MARKET"
        if time(16) < local <= time(20):
            return "AFTER_HOURS"
        return "CLOSED"
    return "UNKNOWN"


def _freshness(quote_time: str | None, fetched_at: str | None) -> str:
    if not quote_time or not fetched_at:
        return "UNKNOWN"
    try:
        q = datetime.fromisoformat(quote_time.replace("Z", "+00:00"))
        f = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
        if q.tzinfo is None:
            return "UNKNOWN"
        age = (f - q).total_seconds()
        if age < 0:
            return "FAIL"
        if age <= 900:
            return "FRESH"
        if age <= 86400 * 3:
            return "RECENT"
        return "STALE"
    except ValueError:
        return "UNKNOWN"


def _latency_seconds(quote_time: str | None, fetched_at: str | None) -> float | None:
    if not quote_time or not fetched_at:
        return None
    try:
        q = datetime.fromisoformat(quote_time.replace("Z", "+00:00"))
        f = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
        if q.tzinfo is None:
            return None
        return round((f - q).total_seconds(), 3)
    except ValueError:
        return None


def _validate(evidence: dict[str, Any], endpoint: str, fetched_at: str | None, market: str) -> tuple[str, list[str], str, str | None, str | None, float | None]:
    field = str(evidence.get("field", ""))
    value = evidence.get("value")
    messages: list[str] = []
    status = "PASS"
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            return "FAIL", ["数值不是有限值"], "FAIL", None, None, None
        if field in {"price", "kline_close_latest", "kline_open_qfq", "kline_close_qfq"} and value <= 0:
            return "FAIL", ["价格为零或负数"], "FAIL", None, None, None
        if field in {"pb", "pe_ttm", "market_cap"} and value == 0:
            status = "NOT_AVAILABLE"
            messages.append("零值按该端点语义视为缺失，不能当作真实估值")
    raw_quote_time = evidence.get("quote_time") or (evidence.get("value") if field == "quote_time" else None)
    raw_quote_time, quote_time = parse_quote_time(raw_quote_time, market)
    freshness = _freshness(quote_time, fetched_at)
    if freshness == "FAIL":
        status = "FAIL"
        messages.append("行情时间晚于查询时间")
    return status, messages, freshness, raw_quote_time, quote_time, _latency_seconds(quote_time, fetched_at)


def envelope_records(envelope: dict[str, Any], endpoint: str) -> list[QualityRecord]:
    status = str(envelope.get("status", "failed"))
    fetched_at = envelope.get("fetched_at")
    out: list[QualityRecord] = []
    for evidence in envelope.get("evidence", []) or []:
        if not isinstance(evidence, dict):
            continue
        market = str(evidence.get("market", envelope.get("market", "")))
        field_status, messages, freshness, raw_quote_time, quote_time, latency = _validate(evidence, endpoint, fetched_at, market)
        endpoint_state = _endpoint_status(status)
        note = str(evidence.get("note", ""))
        fallback_session = None
        if evidence.get("field") == "session_phase":
            fallback_session = str(evidence.get("value"))
        out.append(QualityRecord(
            symbol=str(evidence.get("symbol", envelope.get("symbol", ""))),
            market=market,
            instrument_type=_instrument_type(str(evidence.get("symbol", "")), endpoint, note),
            field=str(evidence.get("field", "")),
            value=evidence.get("value"),
            currency=evidence.get("currency"),
            unit=evidence.get("unit"),
            source=evidence.get("source") or envelope.get("primary_source"),
            raw_quote_time=raw_quote_time,
            quote_time=quote_time,
            fetched_at=fetched_at,
            latency_seconds=latency,
            timezone=_tz(market),
            market_session=_session(quote_time, market, fallback_session),
            frequency="1D" if "kline" in endpoint else "snapshot",
            adjustment=evidence.get("adjustment"),
            freshness=freshness,
            endpoint_status=endpoint_state,
            field_status=field_status,
            validation_status=field_status,
            raw_data_reference=evidence.get("raw_ref"),
            validation_messages=messages,
        ))
    if not out:
        out.append(QualityRecord(
            symbol=str(envelope.get("symbol", "")), market=str(envelope.get("market", "")),
            instrument_type=_instrument_type(str(envelope.get("symbol", "")), endpoint),
            field="__endpoint__", value=None, currency=None, unit=None,
            source=envelope.get("primary_source"), raw_quote_time=None, quote_time=None, fetched_at=fetched_at,
            latency_seconds=None,
            timezone=_tz(str(envelope.get("market", ""))), market_session="unknown",
            frequency=None, adjustment=None, freshness="UNKNOWN",
            endpoint_status=_endpoint_status(status), field_status="FAIL" if status == "failed" else "UNKNOWN",
            validation_status="FAIL" if status == "failed" else "UNKNOWN",
            raw_data_reference=None,
            validation_messages=[str(e.get("error", e)) for e in envelope.get("errors", [])] or ["没有证据"]
        ))
    return out


def fetch_endpoint(endpoint: str, symbol: str, args: dict[str, Any] | None = None,
                   out_root: Path | None = None, timeout: int = 60) -> dict[str, Any]:
    """调用原版取数器并返回 envelope、raw 路径和质量对象。"""
    out_root = (out_root or Path(tempfile.mkdtemp(prefix="vibe-v11-fetch-"))).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    cmd = [str(PYTHON), str(FETCH_SCRIPT), "--endpoint", endpoint, "--symbol", symbol,
           "--args", json.dumps(args or {}, ensure_ascii=False), "--out-dir", str(out_root),
           "--timeout", str(timeout)]
    env = os.environ.copy()
    # The upstream UI stores SEC contact in .local/sec-contact.json. Reuse it
    # for the original SEC fetcher without printing or persisting the value in
    # extension reports.
    contact_file = PRODUCT_ROOT / ".local" / "sec-contact.json"
    if "sec" in endpoint and contact_file.exists() and "VRA_SEC_CONTACT" not in env:
        try:
            contact = json.loads(contact_file.read_text(encoding="utf-8")).get("contact")
            if isinstance(contact, str) and contact:
                env["VRA_SEC_CONTACT"] = contact
        except (OSError, json.JSONDecodeError):
            pass
    proc = subprocess.run(cmd, cwd=PRODUCT_ROOT, env=env, capture_output=True, text=True, timeout=timeout + 20)
    envelope_path = out_root / "fetch" / f"{endpoint}.json"
    if envelope_path.exists():
        envelope = json.loads(envelope_path.read_text(encoding="utf-8"))
    else:
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError:
            envelope = {"status": "failed", "symbol": symbol, "errors": [{"error": proc.stderr[-500:]}]}
    return {
        "endpoint": endpoint,
        "symbol": symbol,
        "exit_code": proc.returncode,
        "envelope": envelope,
        "out_dir": str(out_root),
        "quality": [asdict(r) for r in envelope_records(envelope, endpoint)],
    }


def read_raw_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    """从端点的 raw extracted JSON 读取完整序列。"""
    envelope = result["envelope"]
    out_dir = Path(result["out_dir"])
    refs = (envelope.get("extra") or {}).get("raw_files") or []
    for ref in reversed(refs):
        if "extracted" not in str(ref) or not str(ref).endswith(".json"):
            continue
        p = out_dir / str(ref)
        if p.exists():
            doc = json.loads(p.read_text(encoding="utf-8"))
            rows = doc.get("rows") if isinstance(doc, dict) else None
            if isinstance(rows, list):
                return [r for r in rows if isinstance(r, dict)]
    return []


def write_quality_report(path: Path, results: Iterable[dict[str, Any]], metadata: dict[str, Any] | None = None) -> None:
    payload = {"generated_at": datetime.now(timezone.utc).isoformat(), "metadata": metadata or {}, "results": list(results)}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
