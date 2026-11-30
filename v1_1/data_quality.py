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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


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
    quote_time: str | None
    fetched_at: str | None
    timezone: str | None
    market_session: str
    frequency: str | None
    adjustment: str | None
    freshness: str
    validation_status: str
    raw_data_reference: str | None
    validation_messages: list[str]


def _tz(market: str) -> str:
    return {"CN": "Asia/Shanghai", "US": "America/New_York", "HK": "Asia/Hong_Kong"}.get(market, "unknown")


def _instrument_type(symbol: str, endpoint: str) -> str:
    if "kline" in endpoint:
        return "etf_or_equity_price_series"
    if "quote" in endpoint:
        return "etf_or_equity_quote"
    return "public_security_data"


def _freshness(quote_time: str | None, fetched_at: str | None) -> str:
    if not quote_time or not fetched_at:
        return "UNKNOWN"
    try:
        q = datetime.fromisoformat(quote_time.replace("Z", "+00:00"))
        f = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
        if q.tzinfo is None:
            return "DATE_ONLY"
        age = (f - q).total_seconds()
        if age < 0:
            return "FAIL"
        if age <= 900:
            return "FRESH"
        if age <= 86400 * 3:
            return "RECENT"
        return "STALE"
    except ValueError:
        return "DATE_ONLY" if len(quote_time) == 10 else "UNKNOWN"


def _validate(evidence: dict[str, Any], endpoint: str, fetched_at: str | None) -> tuple[str, list[str], str]:
    field = str(evidence.get("field", ""))
    value = evidence.get("value")
    messages: list[str] = []
    status = "PASS"
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            return "FAIL", ["数值不是有限值"], "FAIL"
        if field in {"price", "kline_close_latest", "kline_open_qfq", "kline_close_qfq"} and value <= 0:
            return "FAIL", ["价格为零或负数"], "FAIL"
        if field in {"pb", "pe_ttm", "market_cap"} and value == 0:
            status = "PARTIAL"
            messages.append("零值按该端点语义视为缺失，不能当作真实估值")
    quote_time = evidence.get("period") or evidence.get("as_of")
    freshness = _freshness(str(quote_time) if quote_time else None, fetched_at)
    if freshness == "FAIL":
        status = "FAIL"
        messages.append("行情时间晚于查询时间")
    return status, messages, freshness


def envelope_records(envelope: dict[str, Any], endpoint: str) -> list[QualityRecord]:
    status = str(envelope.get("status", "failed"))
    fetched_at = envelope.get("fetched_at")
    out: list[QualityRecord] = []
    for evidence in envelope.get("evidence", []) or []:
        if not isinstance(evidence, dict):
            continue
        market = str(evidence.get("market", envelope.get("market", "")))
        validation, messages, freshness = _validate(evidence, endpoint, fetched_at)
        if status == "partial" and validation == "PASS":
            validation = "PARTIAL"
            messages.append("端点信封状态为 partial")
        out.append(QualityRecord(
            symbol=str(evidence.get("symbol", envelope.get("symbol", ""))),
            market=market,
            instrument_type=_instrument_type(str(evidence.get("symbol", "")), endpoint),
            field=str(evidence.get("field", "")),
            value=evidence.get("value"),
            currency=evidence.get("currency"),
            unit=evidence.get("unit"),
            source=evidence.get("source") or envelope.get("primary_source"),
            quote_time=str(evidence.get("period") or evidence.get("as_of") or "") or None,
            fetched_at=fetched_at,
            timezone=_tz(market),
            market_session="unknown_from_daily_endpoint",
            frequency="1D" if "kline" in endpoint else "snapshot",
            adjustment=evidence.get("adjustment"),
            freshness=freshness,
            validation_status=validation,
            raw_data_reference=evidence.get("raw_ref"),
            validation_messages=messages,
        ))
    if not out:
        out.append(QualityRecord(
            symbol=str(envelope.get("symbol", "")), market=str(envelope.get("market", "")),
            instrument_type=_instrument_type(str(envelope.get("symbol", "")), endpoint),
            field="__endpoint__", value=None, currency=None, unit=None,
            source=envelope.get("primary_source"), quote_time=None, fetched_at=fetched_at,
            timezone=_tz(str(envelope.get("market", ""))), market_session="unknown",
            frequency=None, adjustment=None, freshness="UNKNOWN",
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
