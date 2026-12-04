"""Import upstream watch entries and validate a local research shortlist."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .accounts import timestamp, unique_object
from .portfolio import position_code
from .research_snapshot import DIGEST, read_snapshot
from .state import encode

CLASSES = {"RESEARCH", "WATCH", "VALUATION_NOT_MET", "RISK_TOO_HIGH", "INSUFFICIENT_DATA", "EXCLUDED"}
RESEARCH_FIELDS = ("basis", "thesis", "counterevidence", "next_task", "entry_condition", "exit_condition")


def validate_item(row, now):
    symbol = position_code(row["symbol"])
    category = row["classification"]
    priority = row["priority"]
    discovered = timestamp(row["discovered_at"])
    refs = row["source_refs"]
    if (category not in CLASSES or type(priority) is not int or not 1 <= priority <= 3
            or discovered > now or not isinstance(refs, list)
            or not all(isinstance(ref, str) and ref.strip() for ref in refs)):
        raise ValueError("INVALID_OPPORTUNITY")
    record = {"symbol": symbol, "classification": category, "priority": priority,
              "discovered_at": discovered.isoformat(), "source_refs": refs}
    for field in ("name", *RESEARCH_FIELDS):
        text = row.get(field, "")
        if not isinstance(text, str):
            raise ValueError("INVALID_OPPORTUNITY")
        record[field] = text.strip()
    if category != "INSUFFICIENT_DATA" and (not refs or any(not record[field] for field in RESEARCH_FIELDS)):
        raise ValueError("INCOMPLETE_OPPORTUNITY_EVIDENCE")
    return record


def research_evidence(digest, symbol, archive, now):
    if digest is None:
        return {"status": "NOT_LINKED"}
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        return {"status": "UNVERIFIED", "reason": "INVALID_FINGERPRINT"}
    if archive is None:
        return {"status": "UNVERIFIED", "reason": "ARCHIVE_NOT_CONFIGURED"}
    try:
        _, metadata = read_snapshot(archive / f"{digest}.json")
        if metadata["symbol"] != symbol:
            return {"status": "UNVERIFIED", "reason": "SYMBOL_MISMATCH"}
        if timestamp(metadata["captured_at"]) > now:
            return {"status": "UNVERIFIED", "reason": "FUTURE_CAPTURE"}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {"status": "UNVERIFIED", "reason": "SNAPSHOT_UNAVAILABLE_OR_INVALID"}
    complete = (metadata["run_status"] == "complete" and metadata["evidence_scope"] == "COMPLETE"
                and metadata["evidence_unknown_fetch_time"] == 0
                and metadata["evidence_fetched_after_completion"] == 0)
    return {"status": "VERIFIED" if complete else "LIMITED", **metadata}


def read_pool(path, now, *, research_archive=None):
    if path is None:
        return {"status": "NOT_CONFIGURED", "items": []}
    try:
        pool = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
        if type(pool["version"]) is not int or pool["version"] != 1 or not isinstance(pool["items"], list):
            raise ValueError("INVALID_OPPORTUNITY_POOL")
    except (OSError, ValueError, TypeError, KeyError):
        return {"status": "UNAVAILABLE", "items": []}
    by_symbol, invalid_symbols = {}, set()
    invalid = 0
    for row in pool["items"]:
        symbol = row.get("symbol") if isinstance(row, dict) else None
        try:
            item = validate_item(row, now)
            if item["symbol"] in by_symbol or item["symbol"] in invalid_symbols:
                raise ValueError("DUPLICATE_OPPORTUNITY")
            item["research"] = research_evidence(row.get("research_sha256"), item["symbol"], research_archive, now)
            by_symbol[item["symbol"]] = item
        except (ValueError, TypeError, KeyError, AttributeError):
            if isinstance(symbol, str):
                invalid_symbols.add(symbol)
                if by_symbol.pop(symbol, None) is not None:
                    invalid += 1
            invalid += 1
    items = sorted(by_symbol.values(), key=lambda item: (item["priority"], item["symbol"]))
    unverified = sum(item["research"]["status"] == "UNVERIFIED" for item in items)
    return {"status": "PARTIAL" if invalid or unverified else "READY", "items": items, "invalid": invalid,
            "unverified_research": unverified}


def import_watch(token_file, port, destination, now):
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
        client.request("GET", "/ledger/watch",
                       headers={"Authorization": f"Bearer {token_file.read_text().strip()}"})
        response = client.getresponse()
        if response.status != 200:
            raise ValueError(f"WATCH_HTTP_{response.status}")
        limit = 4 * 1024 * 1024
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("WATCH_RESPONSE_TOO_LARGE")
    watches = json.loads(raw, object_pairs_hook=unique_object).get("watch")
    if not isinstance(watches, list):
        raise ValueError("INVALID_WATCH_RESPONSE")
    items = []
    for watch in watches:
        if watch.get("kind") != "watch" or not isinstance(watch["id"], str) or not watch["id"].strip():
            raise ValueError("INVALID_WATCH_RECORD")
        items.append(validate_item({
            "symbol": watch["symbol"], "name": watch.get("name", ""), "discovered_at": watch["created_at"],
            "classification": "INSUFFICIENT_DATA", "priority": 3, "basis": watch.get("note", ""),
            "source_refs": ["upstream-ledger:watch:" + watch["id"]],
        }, now))
    if len({item["symbol"] for item in items}) != len(items):
        raise ValueError("DUPLICATE_WATCH_SYMBOLS")
    write_pool(destination, items)
    return len(items)


def write_pool(destination, items):
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile(dir=destination.parent, prefix=".opportunities-", delete=False) as file:
        pending = Path(file.name)
        try:
            file.write((encode({"version": 1, "items": items}) + "\n").encode())
            file.close()
            os.link(pending, destination)
        finally:
            pending.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--import-watch", type=Path, metavar="TOKEN_FILE")
    parser.add_argument("--research-archive", type=Path)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    try:
        if args.import_watch is not None:
            print(encode({"status": "IMPORTED", "entries": import_watch(args.import_watch, args.port, args.file, now)}))
        else:
            result = read_pool(args.file, now, research_archive=args.research_archive)
            print(encode(result))
            if result["status"] != "READY":
                raise SystemExit(1)
    except FileExistsError:
        parser.exit(1, "opportunity file already exists\n")
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
        parser.exit(1, "could not import upstream watch records\n")


if __name__ == "__main__":
    main()
