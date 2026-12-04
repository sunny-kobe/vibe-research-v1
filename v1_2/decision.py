"""Review a hypothetical CNY trade and record a human decision locally."""
import argparse
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import os
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .accounts import AccountEvidenceError, amount, read_checkpoint, timestamp, unique_object
from .calendar import CN
from .exposure import CASH, analyze, load_disclosure_evidence, normalize_weights, values_by_currency_cny
from .portfolio import position_code
from .research_snapshot import DIGEST, decision_reference
from .risk_policy import evaluate_policy, review_drawdown
from .state import encode
from .strategy import DEFAULT_CONFIG, funding, load_config
from .valuation import benchmark_path, modeled_case
from .valuation_archive import canonical_json, replay_valuation, valuation_reference

ROOT = Path(__file__).resolve().parents[1]
ACTIONS = {"BUY", "HOLD", "REDUCE", "SELL", "WAIT", "UNABLE_TO_JUDGE"}


def proposal_fields(proposal):
    symbol = position_code(proposal["symbol"])
    track = proposal["track"]
    if not symbol.isdecimal() or track not in {"strategic", "tactical"}:
        raise ValueError("CNY_SYMBOL_AND_STRATEGIC_OR_TACTICAL_REQUIRED")
    units, fill, fee = (amount(proposal[key]) for key in ("units", "fill_price_cny", "fee_cny"))
    if units <= 0 or units != units.to_integral_value() or fill <= 0 or fee < 0:
        raise ValueError("INVALID_PROPOSED_QUANTITY_PRICE_OR_FEE")
    return symbol, track, units, fill, fee


def entry_valuation(path, research, symbol, proposal, now):
    reference, report = replay_valuation(path, research, include_report=True)
    if reference["symbol"] != symbol or reference["currency"] != "CNY":
        raise ValueError("REVIEW_VALUATION_SUBJECT_OR_CURRENCY_MISMATCH")
    if timestamp(reference["archived_at"]) > now:
        raise ValueError("VALUATION_SNAPSHOT_AFTER_REVIEW")
    plan = report["assumptions"]
    market_day = date.fromisoformat(report["observed"]["quote_evidence"]["period"])
    if (now.astimezone(CN).date() - market_day).days > plan["max_quote_age_days"]:
        raise ValueError("REVIEW_VALUATION_PRICE_STALE")
    units, fill, fee = (amount(proposal[key]) for key in ("units", "fill_price_cny", "fee_cny"))
    if units <= 0 or fill <= 0 or fee < 0:
        raise ValueError("INVALID_PROPOSED_QUANTITY_PRICE_OR_FEE")
    entry_price = fill + fee / units
    eps = amount(report["model"]["normalized_eps"])
    fcfe = amount(plan["fcfe_per_share"]["value"]) if "fcfe_per_share" in plan else None
    benchmark = benchmark_path(plan["benchmark"], reference["currency"])
    cases = {name: modeled_case(case, eps, entry_price, fcfe, benchmark)
             for name, case in plan["scenarios"].items()}
    return {"reference": reference, "entry_price_per_share": entry_price, "scenarios": cases}


def build_review(checkpoint, policy_path, proposal, *, disclosures=None, config_path=DEFAULT_CONFIG,
                 history=None, valuation_snapshot=None, research_snapshot=None, now=None):
    now = now or datetime.now(timezone.utc)
    symbol, track, units, fill, fee = proposal_fields(proposal)
    if (valuation_snapshot is None) != (research_snapshot is None):
        raise ValueError("REVIEW_VALUATION_AND_RESEARCH_REQUIRED")
    side = proposal.get("side", "BUY")
    if side not in {"BUY", "SELL"}:
        raise ValueError("INVALID_PROPOSAL_SIDE")
    selling = side == "SELL"
    if selling and valuation_snapshot is not None:
        raise ValueError("ENTRY_VALUATION_REQUIRES_BUY_PROPOSAL")
    cfg = load_config(config_path)
    window = timedelta(seconds=cfg["engineering_assumptions"]["ledger_max_age_seconds"])
    root = checkpoint.parent
    entry = json.loads(checkpoint.read_bytes(), object_pairs_hook=unique_object)
    at, _, values, evidence = read_checkpoint(entry, root, window, now, proposed_symbol=symbol)
    ledger = values["confirmed_ledger"]
    pending = amount(ledger["pending_cny"])
    if pending < 0:
        raise ValueError("PENDING_CASH_MUST_BE_NONNEGATIVE")
    policy_raw = policy_path.read_bytes()
    policy = json.loads(policy_raw, object_pairs_hook=unique_object)
    day = at.astimezone(CN).date()

    gross = units * fill
    if selling and fee > gross:
        raise ValueError("SALE_FEE_EXCEEDS_GROSS_PROCEEDS")
    cash_delta = gross - fee if selling else -gross - fee
    mark = values["proposed_mark_cny"]
    position_delta = -units * mark if selling else units * mark
    available = values["available_cny"]
    remaining = available - pending + (0 if selling else cash_delta)
    stale = now - at > window
    cash_status = "UNKNOWN" if stale else "BREACH" if remaining < 0 else "PASS"
    sale = None
    can_project = values["cash_cny"] + cash_delta >= 0
    if selling:
        key = ledger["funding_account"], symbol
        held = values["positions_by_account"].get(key, 0)
        sellable = values["sellable_units_by_account"].get(key)
        breached = units > held or (sellable is not None and units > sellable)
        sale_status = "BREACH" if breached else "UNKNOWN" if stale or sellable is None else "PASS"
        sale = {"status": sale_status, "account": key[0], "held_units": held, "sellable_units": sellable,
                "holding_after_units": held - units if units <= held else None, "net_proceeds_cny": cash_delta}
        can_project = can_project and units <= held

    positions = dict(values["positions_cny"])
    positions[CASH] = values["cash_cny"]
    currencies = values_by_currency_cny(values)
    evidence["checkpoint_at"] = at.isoformat()
    drawdown, drawdown_evidence = review_drawdown(history, window, now, evidence)
    funds, sectors, disclosure_evidence = load_disclosure_evidence(disclosures, day)
    weights = normalize_weights({key: value for key, value in positions.items() if value})
    before_exposure = analyze(weights, funds, day, 120, sectors)
    before = evaluate_policy(
        before_exposure, policy, valuation_currency=normalize_weights(currencies),
        account_leverage_evidence=True, drawdown=drawdown,
    )
    after = after_exposure = None
    projected_nav = values["nav_cny"] + position_delta + cash_delta
    if can_project and projected_nav > 0:
        tactical_symbols = policy.get("tactical_symbols")
        tactical_weight = None
        if tactical_symbols is not None and "max_tactical_weight" in policy.get("limits", {}):
            tactical_value = sum(positions.get(key, 0) for key in set(tactical_symbols))
            if (selling and symbol in tactical_symbols) or (not selling and track == "tactical"):
                tactical_value += position_delta
            tactical_weight = tactical_value / projected_nav
        positions[CASH] += cash_delta
        positions[symbol] = positions.get(symbol, 0) + position_delta
        currencies["CNY"] = currencies.get("CNY", 0) + position_delta + cash_delta
        offsets = {key: value for key, value in positions.items() if value}
        after_exposure = analyze(normalize_weights(offsets), funds, day, 120, sectors)
        after = evaluate_policy(
            after_exposure, policy,
            valuation_currency=normalize_weights({key: value for key, value in currencies.items() if value}),
            account_leverage_evidence=True, drawdown=drawdown, tactical_weight=tactical_weight,
        )

    tactical = None
    if track == "tactical" and not selling:
        params = cfg["engineering_assumptions"]
        if symbol not in cfg["universe"] or cfg["universe"][symbol].get("role") == "watch" or units % params["minimum_lot"]:
            raise ValueError("INVALID_S1_SYMBOL_OR_LOT")
        tactical = {"funding": {"status": "PENDING_VERIFICATION", "reasons": ["GAP_ASSUMPTION_REQUIRED"]},
                    "technical_signal": "NOT_EVALUATED"}
        if "gap_exit_price_cny" in proposal:
            exit_price = amount(proposal["gap_exit_price_cny"])
            exit_fee = amount(proposal.get("gap_exit_fee_cny", 0))
            if not 0 <= exit_price <= fill or exit_fee < 0:
                raise ValueError("INVALID_GAP_EXIT_ASSUMPTION")
            gap_loss = -cash_delta - units * exit_price + exit_fee
            tactical["gap_loss_cny"] = gap_loss
            tactical["funding"] = funding(
                root / entry["ledger"], symbol, cfg, now, float(-cash_delta), float(gap_loss),
                root / entry["holdings_view"], root / entry["accounts_snapshot"], ledger_data=ledger,
            )

    status = "PENDING_VERIFICATION"
    if cash_status == "BREACH" or after is None or after["status"] == "BREACH" or (
            tactical and tactical["funding"]["status"] == "REJECTED") or (sale and sale["status"] == "BREACH"):
        status = "BLOCKED"
    elif (cash_status == "PASS" and after["status"] == "PASS" and tactical is None
          and (sale is None or sale["status"] == "PASS")):
        status = "REVIEW_READY"
    review = {"version": 1, "execution": "HYPOTHETICAL", "status": status, "symbol": symbol, "track": track,
            "generated_at": now.isoformat(), "evidence": evidence | {
                "risk_policy_sha256": sha256(policy_raw).hexdigest(),
                "strategy_config_sha256": sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest(),
            },
            "proposal": {"units": units, "fill_price_cny": fill, "fee_cny": fee, "marked_price_cny": mark},
            "cash": {"status": cash_status, "available_cny": available, "pending_cny": pending,
                     "after_pending_and_trade_cny": remaining},
            "projection": {"starting_nav_cny": values["nav_cny"], "projected_nav_cny": projected_nav if after else None,
                           "position_after_cny": positions.get(symbol, 0) if after else None,
                           "position_after_weight": positions[symbol] / projected_nav if after else None},
            "policy": {"before": before, "after": after, "drawdown_scope": "HISTORICAL_ONLY",
                       "drawdown_evidence": drawdown_evidence},
            "exposure": {"before": before_exposure, "after": after_exposure, "evidence": disclosure_evidence},
            "tactical": tactical}
    if sale is None:
        review["cash"]["trade_debit_cny"] = -cash_delta
    else:
        review["side"] = side
        review["sale"] = sale
        review["cash"]["proceeds_in_available_cash"] = False
    if valuation_snapshot is not None:
        review["entry_valuation"] = entry_valuation(valuation_snapshot, research_snapshot, symbol,
                                                     review["proposal"], now)
    return review


def record_decision(review_path, note, archive, *, previous=None, retrospective=None, research_snapshots=(),
                    valuation_snapshot=None, now=None):
    now = now or datetime.now(timezone.utc)
    raw = review_path.read_bytes()
    review = json.loads(raw, object_pairs_hook=unique_object)
    if review.get("execution") != "HYPOTHETICAL" or review.get("status") not in {
        "REVIEW_READY", "BLOCKED", "PENDING_VERIFICATION"
    } or type(review.get("version")) is not int or review["version"] != 1:
        raise ValueError("VALID_TRADE_REVIEW_REQUIRED")
    symbol, track = review["symbol"], review["track"]
    position_code(symbol)
    if track not in {"strategic", "tactical"}:
        raise ValueError("REVIEW_TRACK_INVALID")
    textual = ("reason", "thesis", "valuation_condition", "expected_return_basis", "opportunity_cost_vs_voo_qqqm")
    lists = ("assumptions", "counterevidence", "kill_criteria", "source_refs")
    if note["action"] not in ACTIONS or not all(isinstance(note.get(key), str) and note[key].strip() for key in textual):
        raise ValueError("HUMAN_DECISION_FIELDS_REQUIRED")
    if not all(isinstance(note.get(key), list) and note[key] and
               all(isinstance(entry, str) and entry.strip() for entry in note[key]) for key in lists):
        raise ValueError("DECISION_ASSUMPTIONS_AND_EVIDENCE_REQUIRED")
    review_state = note.get("review_state", "OPEN")
    if review_state not in {"OPEN", "CLOSED"}:
        raise ValueError("INVALID_DECISION_REVIEW_STATE")
    if review_state == "OPEN" and date.fromisoformat(note["next_review_date"]) < now.astimezone(CN).date():
        raise ValueError("NEXT_REVIEW_DATE_IS_PAST")

    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    decision_id, revision, parent = uuid4().hex, 1, None
    if previous:
        previous_raw = previous.read_bytes()
        old = json.loads(previous_raw, object_pairs_hook=unique_object)
        decision_id, old_revision = old["decision_id"], old["revision"]
        if old.get("version") != 1 or not re.fullmatch("[0-9a-f]{32}", decision_id) or (
                type(old_revision) is not int or old_revision < 1):
            raise ValueError("PREVIOUS_REVISION_INVALID")
        prior_path = archive / f"{decision_id}-{old_revision:06d}.json"
        if prior_path.resolve() != previous.resolve() or (old["symbol"], old["track"]) != (symbol, track):
            raise ValueError("PREVIOUS_REVISION_SCOPE_MISMATCH")
        revision = old_revision + 1
        parent = verify_revisions(previous)["latest_sha256"]
        if parent != sha256(previous_raw).hexdigest():
            raise ValueError("PREVIOUS_REVISION_CHANGED")

    attachment = None
    if retrospective is not None:
        outcome_raw = retrospective.read_bytes()
        outcome = json.loads(outcome_raw, object_pairs_hook=unique_object)
        source_revision = outcome["decision_revision"]
        if (previous is None or outcome.get("version") != 1 or outcome["decision_id"] != decision_id
                or type(source_revision) is not int or not 1 <= source_revision < revision
                or (outcome["symbol"], outcome["track"]) != (symbol, track)
                or timestamp(outcome["close_at"]) > now):
            raise ValueError("RETROSPECTIVE_DECISION_SCOPE_MISMATCH")
        source_path = archive / f"{decision_id}-{source_revision:06d}.json"
        if sha256(source_path.read_bytes()).hexdigest() != outcome["decision_sha256"]:
            raise ValueError("RETROSPECTIVE_DECISION_FINGERPRINT_MISMATCH")
        attachment = {"sha256": sha256(outcome_raw).hexdigest(), "report": outcome}
    paths = tuple(research_snapshots)
    references = [decision_reference(path, symbol, now) for path in paths]
    if len({ref["run_id"] for ref in references}) != len(references):
        raise ValueError("DUPLICATE_RESEARCH_RUN_REFERENCE")
    valuation = None
    if valuation_snapshot is not None:
        valuation = valuation_reference(valuation_snapshot, symbol, now)
        source = next((path for path, ref in zip(paths, references)
                       if ref["sha256"] == valuation["research_sha256"]), None)
        if source is None:
            raise ValueError("VALUATION_SOURCE_RESEARCH_NOT_LINKED")
    if "entry_valuation" in review:
        if valuation is None or valuation != review["entry_valuation"]["reference"]:
            raise ValueError("REVIEW_VALUATION_REFERENCE_MISMATCH")
        verify_entry_valuation(review, valuation_snapshot, source, now)
    elif valuation is not None and replay_valuation(valuation_snapshot, source) != valuation:
        raise ValueError("VALUATION_REFERENCE_CHANGED")
    location = archive / f"{decision_id}-{revision:06d}.json"
    record = {"version": 1, "decision_id": decision_id, "revision": revision, "previous_sha256": parent,
              "symbol": symbol, "track": track, "recorded_at": now.isoformat(), "review_sha256": sha256(raw).hexdigest(),
              "decision": note, "review": review}
    if attachment is not None:
        record["retrospective"] = attachment
    if references:
        record["research"] = references
    if valuation is not None:
        record["valuation"] = valuation
    with NamedTemporaryFile(dir=archive, prefix=".decision-", delete=False) as file:
        pending = Path(file.name)
        try:
            file.write((encode(record) + "\n").encode())
            file.close()
            os.link(pending, location)
        finally:
            pending.unlink(missing_ok=True)
    return location


def verify_entry_valuation(review, valuation_path, research_path, recorded_at):
    generated_at = timestamp(review["generated_at"])
    if generated_at > recorded_at:
        raise ValueError("VALUATION_REVIEW_AFTER_DECISION")
    expected = entry_valuation(valuation_path, research_path, review["symbol"], review["proposal"], generated_at)
    if canonical_json(expected) != canonical_json(review["entry_valuation"]):
        raise ValueError("REVIEW_ENTRY_VALUATION_MISMATCH")


def verify_revisions(latest, *, research_archive=None, valuation_archive=None):
    if valuation_archive is not None and research_archive is None:
        raise ValueError("VALUATION_REPLAY_RESEARCH_ARCHIVE_REQUIRED")
    if latest.is_symlink() or not latest.is_file():
        raise ValueError("INVALID_DECISION_ARCHIVE_PATH")
    raw = latest.read_bytes()
    record = json.loads(raw, object_pairs_hook=unique_object)
    uid, revision = record["decision_id"], record["revision"]
    if not re.fullmatch("[0-9a-f]{32}", uid) or type(revision) is not int or revision < 1:
        raise ValueError("INVALID_DECISION_ARCHIVE")
    scope = record["symbol"], record["track"]
    latest_digest = sha256(raw).hexdigest()
    previous_digest = None
    research_count = valuation_count = 0
    for number in range(revision, 0, -1):
        path = latest.parent / f"{uid}-{number:06d}.json"
        if path.is_symlink() or not path.is_file():
            raise ValueError("INVALID_DECISION_ARCHIVE_PATH")
        content = raw if number == revision else path.read_bytes()
        if number == revision and path.resolve() != latest.resolve():
            raise ValueError("INVALID_DECISION_ARCHIVE_PATH")
        if number < revision and sha256(content).hexdigest() != previous_digest:
            raise ValueError("DECISION_REVISION_HASH_MISMATCH")
        current = json.loads(content, object_pairs_hook=unique_object)
        if (current["version"] != 1 or current["decision_id"] != uid or current["revision"] != number
                or (current["symbol"], current["track"]) != scope):
            raise ValueError("DECISION_REVISION_SCOPE_MISMATCH")
        if research_archive is not None:
            for ref in current.get("research", []):
                digest = ref["sha256"]
                if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
                    raise ValueError("INVALID_DECISION_RESEARCH_FINGERPRINT")
                match = decision_reference(
                    research_archive / f"{digest}.json", current["symbol"], timestamp(current["recorded_at"]),
                )
                if match != ref:
                    raise ValueError("DECISION_RESEARCH_REFERENCE_MISMATCH")
                research_count += 1
        entry = current.get("review", {}).get("entry_valuation")
        if entry is not None and entry["reference"] != current.get("valuation"):
            raise ValueError("REVIEW_VALUATION_REFERENCE_MISMATCH")
        if valuation_archive is not None and "valuation" in current:
            valuation = current["valuation"]
            digest = valuation["sha256"]
            if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
                raise ValueError("INVALID_DECISION_VALUATION_FINGERPRINT")
            if valuation["research_sha256"] not in {ref["sha256"] for ref in current.get("research", [])}:
                raise ValueError("VALUATION_SOURCE_RESEARCH_NOT_LINKED")
            path = valuation_archive / f"{digest}.json"
            if valuation_reference(path, current["symbol"], timestamp(current["recorded_at"])) != valuation:
                raise ValueError("DECISION_VALUATION_REFERENCE_MISMATCH")
            source = research_archive / f"{valuation['research_sha256']}.json"
            if entry is not None:
                verify_entry_valuation(current["review"], path, source, timestamp(current["recorded_at"]))
            elif replay_valuation(path, source) != valuation:
                raise ValueError("DECISION_VALUATION_REFERENCE_MISMATCH")
            valuation_count += 1
        previous_digest = current["previous_sha256"]
    if previous_digest is not None:
        raise ValueError("DECISION_FIRST_REVISION_HAS_PARENT")
    result = {"status": "VERIFIED", "decision_id": uid, "revisions": revision, "latest_sha256": latest_digest}
    if research_archive is not None:
        result["research_snapshots_verified"] = research_count
    if valuation_archive is not None:
        result["valuation_snapshots_verified"] = valuation_count
    return result


def read_verified_revision(path):
    verified = verify_revisions(path)
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != verified["latest_sha256"]:
        raise ValueError("DECISION_CHANGED_DURING_REVIEW")
    return json.loads(raw, object_pairs_hook=unique_object), verified["latest_sha256"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("preview")
    preview.add_argument("proposal", type=Path)
    preview.add_argument("--checkpoint", type=Path, required=True)
    preview.add_argument("--risk-policy", type=Path, required=True)
    preview.add_argument("--disclosures", type=Path)
    preview.add_argument("--performance-history", type=Path)
    preview.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    preview.add_argument("--valuation-snapshot", type=Path)
    preview.add_argument("--research-snapshot", type=Path)

    save = commands.add_parser("record")
    save.add_argument("decision", type=Path)
    save.add_argument("--review", type=Path, required=True)
    save.add_argument("--archive", type=Path, default=ROOT / ".local" / "decisions")
    save.add_argument("--previous", type=Path)
    save.add_argument("--retrospective", type=Path)
    save.add_argument("--research-snapshot", type=Path, action="append", default=[])
    save.add_argument("--valuation-snapshot", type=Path)

    verify = commands.add_parser("verify")
    verify.add_argument("latest", type=Path)
    verify.add_argument("--research-archive", type=Path)
    verify.add_argument("--valuation-archive", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "preview":
            proposal = json.loads(args.proposal.read_bytes(), object_pairs_hook=unique_object)
            print(encode(build_review(args.checkpoint, args.risk_policy, proposal, disclosures=args.disclosures,
                                      config_path=args.config, history=args.performance_history,
                                      valuation_snapshot=args.valuation_snapshot, research_snapshot=args.research_snapshot)))
        elif args.command == "record":
            note = json.loads(args.decision.read_bytes(), object_pairs_hook=unique_object)
            record = record_decision(args.review, note, args.archive, previous=args.previous,
                                     retrospective=args.retrospective, research_snapshots=args.research_snapshot,
                                     valuation_snapshot=args.valuation_snapshot)
            print(encode({"status": "RECORDED", "revision_file": str(record)}))
        else:
            print(encode(verify_revisions(args.latest, research_archive=args.research_archive,
                                          valuation_archive=args.valuation_archive)))
    except AccountEvidenceError as exc:
        parser.exit(1, f"account evidence unavailable: {exc}\n")
    except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        reason = str(exc)
        public_reason = reason if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", reason) else type(exc).__name__
        parser.exit(1, f"decision workflow failed: {public_reason}\n")


if __name__ == "__main__":
    main()
