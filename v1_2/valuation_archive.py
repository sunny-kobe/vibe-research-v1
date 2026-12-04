"""Keep immutable valuation inputs and replay the original result."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .accounts import timestamp
from .research_snapshot import DIGEST, MAX_PAYLOAD, read_object, read_snapshot
from .state import encode
from .valuation import CUMULATIVE_MODEL_VERSION, MODEL_VERSION, report_from_sources

ROOT = Path(__file__).resolve().parents[1]
MAX_ARCHIVE = MAX_PAYLOAD * 3


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False, default=str)


def capture_valuation(plan, research, archive, *, financials=None, now=None):
    now = now or datetime.now(timezone.utc)
    plan_raw = plan.read_bytes()
    financial_raw = financials.read_bytes() if financials is not None else None
    snapshot, metadata = read_snapshot(research)
    output = report_from_sources(plan_raw, snapshot, metadata, financial_raw, now=now)
    payload = {
        "version": 1, "archived_at": now.astimezone(timezone.utc).isoformat(),
        "inputs": {"plan_json": plan_raw.decode("utf-8"),
                   "reported_financials_json": financial_raw.decode("utf-8") if financial_raw is not None else None},
        "report": output,
    }
    body = (encode(payload) + "\n").encode()
    if len(body) > MAX_ARCHIVE:
        raise ValueError("VALUATION_ARCHIVE_TOO_LARGE")
    archive.mkdir(mode=0o700, parents=True, exist_ok=True)
    location = archive / f"{sha256(body).hexdigest()}.json"
    with NamedTemporaryFile(dir=archive, prefix=".valuation-", delete=False) as handle:
        pending = Path(handle.name)
        try:
            handle.write(body)
            handle.close()
            try:
                os.link(pending, location)
            except FileExistsError:
                read_valuation(location)
        finally:
            pending.unlink(missing_ok=True)
    return location


def read_valuation(path):
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("VALUATION_SNAPSHOT_UNAVAILABLE")
        with path.open("rb") as handle:
            raw = handle.read(MAX_ARCHIVE + 1)
    except OSError as exc:
        raise ValueError("VALUATION_SNAPSHOT_UNAVAILABLE") from exc
    if len(raw) > MAX_ARCHIVE:
        raise ValueError("VALUATION_ARCHIVE_TOO_LARGE")
    digest = sha256(raw).hexdigest()
    if path.name != f"{digest}.json":
        raise ValueError("VALUATION_SNAPSHOT_HASH_MISMATCH")
    stored = read_object(raw)
    report = stored["report"]
    meta = report["provenance"]
    inputs = stored["inputs"]
    plan = inputs["plan_json"].encode("utf-8")
    financials = inputs["reported_financials_json"]
    financial_hash = sha256(financials.encode("utf-8")).hexdigest() if financials is not None else None
    source_hash = meta["research"]["sha256"]
    if (type(stored["version"]) is not int or stored["version"] != 1
            or report["status"] != "ASSUMPTION_SCENARIOS" or not isinstance(source_hash, str)
            or not DIGEST.fullmatch(source_hash)
            or meta["research"]["symbol"] != report["symbol"]
            or not timestamp(meta["research"]["captured_at"]) <= timestamp(report["valuation_at"]) <= timestamp(stored["archived_at"])):
        raise ValueError("VALUATION_ARCHIVE_SCOPE_MISMATCH")
    if sha256(plan).hexdigest() != meta["plan_sha256"] or financial_hash != meta["reported_financials_sha256"]:
        raise ValueError("VALUATION_ARCHIVE_INPUT_HASH_MISMATCH")
    if canonical_json(read_object(plan)) != canonical_json(report["assumptions"]):
        raise ValueError("VALUATION_ARCHIVED_ASSUMPTIONS_MISMATCH")
    summary = {"sha256": digest, "research_sha256": source_hash,
               "symbol": report["symbol"], "currency": report["currency"],
               "valuation_at": report["valuation_at"], "archived_at": stored["archived_at"],
               "model_version": report["model_version"], "status": report["status"]}
    return stored, summary


def replay_valuation(path, research, *, include_report=False):
    stored, meta = read_valuation(path)
    snapshot, provenance = read_snapshot(research)
    expected_report = stored["report"]
    if expected_report["model_version"] not in {MODEL_VERSION, CUMULATIVE_MODEL_VERSION}:
        raise ValueError("VALUATION_REPLAY_MODEL_VERSION_UNSUPPORTED")
    if canonical_json(provenance) != canonical_json(expected_report["provenance"]["research"]):
        raise ValueError("VALUATION_REPLAY_RESEARCH_MISMATCH")
    plan = stored["inputs"]["plan_json"].encode("utf-8")
    financials = stored["inputs"]["reported_financials_json"]
    replayed = report_from_sources(
        plan, snapshot, provenance, financials.encode("utf-8") if financials is not None else None,
        now=timestamp(stored["archived_at"]),
    )
    if canonical_json(replayed) != canonical_json(expected_report):
        raise ValueError("VALUATION_REPLAY_MISMATCH")
    return (meta, replayed) if include_report else meta


def valuation_reference(path, symbol, recorded_at):
    _, meta = read_valuation(path)
    if meta["symbol"] != symbol:
        raise ValueError("VALUATION_SNAPSHOT_SUBJECT_MISMATCH")
    if timestamp(meta["archived_at"]) > recorded_at:
        raise ValueError("VALUATION_SNAPSHOT_AFTER_DECISION")
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    capture = commands.add_parser("capture")
    capture.add_argument("plan", type=Path)
    capture.add_argument("--research", type=Path, required=True)
    capture.add_argument("--reported-financials", type=Path)
    capture.add_argument("--archive", type=Path, default=ROOT / ".local" / "valuation")
    verify = commands.add_parser("verify")
    verify.add_argument("snapshot", type=Path)
    verify.add_argument("--research-archive", type=Path, default=ROOT / ".local" / "research")
    args = parser.parse_args()
    try:
        if args.action == "capture":
            path = capture_valuation(args.plan, args.research, args.archive, financials=args.reported_financials)
            _, meta = read_valuation(path)
        else:
            path = args.snapshot
            _, meta = read_valuation(path)
            meta = replay_valuation(path, args.research_archive / f"{meta['research_sha256']}.json")
        result = meta | {"snapshot_file": str(path)}
        if args.action == "verify":
            result["replay"] = "MATCHED"
        print(encode(result))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError) as exc:
        detail = str(exc)
        reason = detail if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", detail) else type(exc).__name__
        parser.exit(1, f"valuation archive failed: {reason}\n")


if __name__ == "__main__":
    main()
