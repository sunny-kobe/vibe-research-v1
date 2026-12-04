"""Capture validated upstream research and bind a decision to the captured version."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .accounts import timestamp, unique_object
from .portfolio import position_code
from .state import encode

ROOT = Path(__file__).resolve().parents[1]
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}")
DIGEST = re.compile(r"[0-9a-f]{64}")
COMPLETE_CODE = {"complete": 0, "incomplete": 2}
MAX_PAYLOAD = 16 * 1024 * 1024
EVIDENCE_KEY = ("field", "period", "source", "endpoint", "unit", "currency", "adjustment", "record_key")


def read_object(raw):
    data = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(data, dict):
        raise ValueError("RESEARCH_OBJECT_REQUIRED")
    return data


def build_snapshot(manifest, report, evidence, *, captured_at):
    run_id = manifest["run_id"]
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or (
        report.get("run_id") != run_id or evidence.get("run_id") != run_id
    ):
        raise ValueError("RESEARCH_RUN_ID_MISMATCH")
    if manifest.get("test_scenario") is not False:
        raise ValueError("SYNTHETIC_RESEARCH_EXCLUDED")
    status, gate = manifest.get("status"), manifest.get("gate")
    if (status not in COMPLETE_CODE or type(manifest.get("exit_code")) is not int
            or manifest["exit_code"] != COMPLETE_CODE[status] or manifest.get("cancelled")
            or not isinstance(gate, dict) or gate.get("ok") is not True or manifest.get("final_errors") != []
            or report.get("run_status") != status or report.get("availability") != "ready"):
        raise ValueError("RESEARCH_FINAL_VALIDATION_REQUIRED")
    if not isinstance(report.get("report"), str) or not report["report"].strip():
        raise ValueError("RESEARCH_REPORT_REQUIRED")
    if report.get("appendix") is not None and not isinstance(report["appendix"], str):
        raise ValueError("RESEARCH_APPENDIX_INVALID")

    completed = timestamp(manifest["finished_at"])
    captured = timestamp(captured_at.isoformat())
    if completed > captured:
        raise ValueError("RESEARCH_COMPLETES_AFTER_CAPTURE")
    market, symbol = manifest["market"], manifest["symbol"]
    if market in {"CN", "SH", "SZ", "BJ"} and isinstance(symbol, str) and re.fullmatch(r"[0-9]{6}", symbol):
        canonical = position_code(symbol)
    elif market == "HK" and isinstance(symbol, str) and re.fullmatch(r"[0-9]{5}(?:\.HK)?", symbol):
        canonical = position_code(symbol if symbol.endswith(".HK") else symbol + ".HK")
    elif market == "US" and isinstance(symbol, str) and symbol[:1].isalpha():
        canonical = position_code(symbol)
    else:
        raise ValueError("RESEARCH_SUBJECT_INVALID")
    total, items = evidence.get("total"), evidence.get("items")
    if type(total) is not int or not isinstance(items, list) or not all(isinstance(row, dict) for row in items) or (
        total < len(items)
    ):
        raise ValueError("RESEARCH_EVIDENCE_RESPONSE_INVALID")

    unknown_time = fetched_after_run = 0
    for row in items:
        try:
            fetched = timestamp(row["fetched_at"])
        except (KeyError, TypeError, ValueError):
            unknown_time += 1
            continue
        if fetched > captured:
            raise ValueError("RESEARCH_EVIDENCE_FETCHED_AFTER_CAPTURE")
        if fetched > completed:
            fetched_after_run += 1

    expected = manifest.get("evidence_count")
    scope = ("COUNT_MISMATCH" if type(expected) is int and expected != total else
             "CAPPED" if total > len(items) else "COMPLETE" if items else "EMPTY")
    return {
        "version": 1, "metadata": {"run_id": run_id, "symbol": canonical, "market": market,
            "run_status": status, "finished_at": completed.isoformat(), "captured_at": captured.isoformat(),
            "evidence_scope": scope, "evidence_count": len(items), "evidence_total": total,
            "evidence_unknown_fetch_time": unknown_time, "evidence_fetched_after_completion": fetched_after_run},
        "manifest": manifest, "report": report, "evidence": evidence,
    }


def capture_snapshot(run_id, token_file, port, now=None):
    if not RUN_ID.fullmatch(run_id) or not 1 <= port <= 65535:
        raise ValueError("INVALID_LOCAL_RESEARCH_ENDPOINT")
    token = token_file.read_text(encoding="utf-8").strip()
    http = HTTPConnection("127.0.0.1", port, timeout=10)

    def fetch(name):
        http.request("GET", f"/runs/{run_id}/{name}", headers={"Authorization": f"Bearer {token}"})
        response = http.getresponse()
        data = response.read(MAX_PAYLOAD + 1)
        if response.status != 200 or len(data) > MAX_PAYLOAD:
            raise ValueError("RESEARCH_RESPONSE_UNAVAILABLE_OR_TOO_LARGE")
        return read_object(data)

    try:
        manifest = fetch("manifest")
        report = fetch("report")
        if report.get("availability") != "ready":
            raise ValueError("RESEARCH_FINAL_VALIDATION_REQUIRED")
        evidence = fetch("evidence?limit=2000")
        if (evidence != fetch("evidence?limit=2000") or report != fetch("report")
                or manifest != fetch("manifest")):
            raise ValueError("RESEARCH_CHANGED_DURING_CAPTURE")
    finally:
        http.close()
    return build_snapshot(manifest, report, evidence, captured_at=now or datetime.now(timezone.utc))


def write_snapshot(snapshot, archive):
    body = (encode(snapshot) + "\n").encode()
    if len(body) > MAX_PAYLOAD * 3:
        raise ValueError("RESEARCH_SNAPSHOT_TOO_LARGE")
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    location = archive / f"{sha256(body).hexdigest()}.json"
    with NamedTemporaryFile(dir=archive, prefix=".research-", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(body)
            file.close()
            try:
                os.link(temporary, location)
            except FileExistsError:
                read_snapshot(location)  # Existing identical content is safely reusable.
        finally:
            temporary.unlink(missing_ok=True)
    return location


def read_snapshot(path):
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("RESEARCH_SNAPSHOT_UNAVAILABLE")
        with path.open("rb") as file:
            raw = file.read(MAX_PAYLOAD * 3 + 1)
    except OSError as exc:
        raise ValueError("RESEARCH_SNAPSHOT_UNAVAILABLE") from exc
    if len(raw) > MAX_PAYLOAD * 3:
        raise ValueError("RESEARCH_SNAPSHOT_TOO_LARGE")
    fingerprint = sha256(raw).hexdigest()
    if path.name != f"{fingerprint}.json":
        raise ValueError("RESEARCH_SNAPSHOT_HASH_MISMATCH")
    stored = read_object(raw)
    checked = build_snapshot(stored["manifest"], stored["report"], stored["evidence"],
                             captured_at=timestamp(stored["metadata"]["captured_at"]))
    if checked != stored:
        raise ValueError("RESEARCH_SNAPSHOT_METADATA_MISMATCH")
    return stored, stored["metadata"] | {"sha256": fingerprint}


def decision_reference(path, symbol, recorded_at):
    _, metadata = read_snapshot(path)
    if metadata["symbol"] != symbol:
        raise ValueError("RESEARCH_SNAPSHOT_SUBJECT_MISMATCH")
    if timestamp(metadata["captured_at"]) > recorded_at:
        raise ValueError("RESEARCH_SNAPSHOT_AFTER_DECISION")
    return metadata


def index_evidence(items, finished_at):
    indexed = defaultdict(list)
    skipped = 0
    cutoff = timestamp(finished_at)
    for row in items:
        key = tuple(row[field] if row.get(field) is not None else "" for field in EVIDENCE_KEY)
        if not isinstance(row.get("id"), str) or not row["id"] or row.get("value") is None or (
                any(not isinstance(value, str) for value in key)
                or any(not row.get(field) for field in ("field", "period", "source", "unit"))):
            skipped += 1
            continue
        try:
            fetched_at = timestamp(row["fetched_at"])
            value = json.dumps(row["value"], sort_keys=True, ensure_ascii=False, allow_nan=False)
        except (ValueError, KeyError, TypeError):
            skipped += 1
            continue
        if fetched_at > cutoff:
            skipped += 1
            continue
        indexed[key].append((row, value))
    return indexed, skipped


def compare_snapshots(earlier, later):
    baseline, old = read_snapshot(earlier)
    updated, new = read_snapshot(later)
    if (old["symbol"], old["market"]) != (new["symbol"], new["market"]):
        raise ValueError("RESEARCH_COMPARISON_SUBJECT_MISMATCH")
    if old["run_id"] == new["run_id"] or timestamp(old["finished_at"]) >= timestamp(new["finished_at"]):
        raise ValueError("RESEARCH_COMPARISON_REQUIRES_ORDERED_RUNS")

    before, skipped_before = index_evidence(baseline["evidence"]["items"], old["finished_at"])
    after, skipped_after = index_evidence(updated["evidence"]["items"], new["finished_at"])
    changes, conflicts = [], []
    counts = {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}
    for key in sorted(before.keys() | after.keys()):
        previous_entries = before.get(key, [])
        current_entries = after.get(key, [])
        old_values = {value for _, value in previous_entries}
        new_values = {value for _, value in current_entries}
        identity = dict(zip(EVIDENCE_KEY, key, strict=True))
        if len(old_values) > 1 or len(new_values) > 1:
            conflicts.append(identity | {"earlier_ids": [row["id"] for row, _ in previous_entries],
                                         "later_ids": [row["id"] for row, _ in current_entries]})
            continue
        if not previous_entries:
            kind = "added"
        elif not current_entries:
            kind = "removed"
        else:
            kind = "unchanged" if old_values == new_values else "changed"
        counts[kind] += 1
        if kind != "unchanged":
            earlier_row = previous_entries[0][0] if previous_entries else None
            later_row = current_entries[0][0] if current_entries else None
            changes.append(identity | {
                "kind": kind,
                "earlier": {"id": earlier_row["id"], "value": earlier_row["value"]} if earlier_row else None,
                "later": {"id": later_row["id"], "value": later_row["value"]} if later_row else None,
            })
    coverage_limited = (old["evidence_scope"] != "COMPLETE" or new["evidence_scope"] != "COMPLETE"
                        or skipped_before or skipped_after or conflicts)
    return {"status": "PARTIAL" if coverage_limited else "COMPARED", "symbol": old["symbol"],
            "earlier": old, "later": new, "counts": counts, "changes": changes, "conflicts": conflicts,
            "unmatched_rows": {"earlier": skipped_before, "later": skipped_after}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    capture = commands.add_parser("capture")
    capture.add_argument("run_id")
    capture.add_argument("--token-file", type=Path, required=True)
    capture.add_argument("--port", type=int, default=8765)
    capture.add_argument("--archive", type=Path, default=ROOT / ".local" / "research")
    inspect = commands.add_parser("inspect")
    inspect.add_argument("snapshot", type=Path)
    compare = commands.add_parser("compare")
    compare.add_argument("earlier", type=Path)
    compare.add_argument("later", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "compare":
            print(encode(compare_snapshots(args.earlier, args.later)))
            return
        if args.action == "capture":
            stored = write_snapshot(capture_snapshot(args.run_id, args.token_file, args.port), args.archive)
        else:
            stored = args.snapshot
        _, meta = read_snapshot(stored)
        print(encode(meta | {"snapshot_file": str(stored)}))
    except (OSError, HTTPException, AttributeError, ValueError, TypeError, KeyError) as exc:
        detail = str(exc)
        reason = detail if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", detail) else type(exc).__name__
        parser.exit(1, f"research snapshot failed: {reason}\n")


if __name__ == "__main__":
    main()
