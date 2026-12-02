from datetime import timedelta
from hashlib import sha256
import json

import pytest

from v1_2.decision import record_decision, verify_revisions
from v1_2.research_snapshot import write_snapshot
from v1_2.tests.test_valuation import CUTOFF, inputs
from v1_2.valuation_archive import capture_valuation, replay_valuation, valuation_reference


ARCHIVED = CUTOFF + timedelta(minutes=1)
DECIDED = ARCHIVED + timedelta(minutes=1)


def write(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def note():
    return {"action": "WAIT", "reason": "Synthetic", "thesis": "Synthetic", "valuation_condition": "Synthetic",
            "expected_return_basis": "Assumptions only", "opportunity_cost_vs_voo_qqqm": "Synthetic",
            "assumptions": ["synthetic"], "counterevidence": ["synthetic"], "kill_criteria": ["synthetic"],
            "source_refs": ["synthetic"], "next_review_date": "2026-12-03"}


def test_replay_recalculates_saved_inputs_and_rejects_altered_result(tmp_path, inputs):
    snapshot, plan = inputs
    research = write_snapshot(snapshot, tmp_path / "research")
    raw_plan = write(tmp_path / "plan.json", plan)
    archive = tmp_path / "valuation"
    captured = capture_valuation(raw_plan, research, archive, now=ARCHIVED)
    replayed = replay_valuation(captured, research)
    assert replayed["sha256"] == captured.stem
    assert replayed["model_version"] == "equity-valuation-1"
    assert captured.stat().st_mode & 0o777 == 0o600
    bundle = json.loads(captured.read_bytes())
    bundle["report"]["model"]["normalized_eps"] = "12345"
    altered = json.dumps(bundle, ensure_ascii=False).encode()
    forged = archive / f"{sha256(altered).hexdigest()}.json"
    forged.write_bytes(altered)
    with pytest.raises(ValueError, match="VALUATION_REPLAY_MISMATCH"):
        replay_valuation(forged, research)
    with pytest.raises(ValueError, match="VALUATION_SNAPSHOT_AFTER_DECISION"):
        valuation_reference(captured, "NVDA", CUTOFF)


def test_record_requires_matching_research_and_preserves_older_model(tmp_path, inputs):
    snapshot, plan = inputs
    research = write_snapshot(snapshot, tmp_path / "research")
    plan_path = write(tmp_path / "plan.json", plan)
    archive = tmp_path / "valuation"
    original = capture_valuation(plan_path, research, archive, now=ARCHIVED)
    preview = write(tmp_path / "preview.json", {"execution": "HYPOTHETICAL", "status": "BLOCKED",
                                                "version": 1, "symbol": "NVDA", "track": "strategic"})
    decisions = tmp_path / "decisions"
    with pytest.raises(ValueError, match="VALUATION_SOURCE_RESEARCH_NOT_LINKED"):
        record_decision(preview, note(), decisions, valuation_snapshot=original, now=DECIDED)
    first = record_decision(preview, note(), decisions, research_snapshots=[research],
                            valuation_snapshot=original, now=DECIDED)
    before = json.loads(first.read_bytes())
    assert before["valuation"]["sha256"] == original.stem
    assert before["review"]["status"] == "BLOCKED"

    plan["scenarios"]["base"]["valuation_pe"] = "14"
    write(plan_path, plan)
    revised = capture_valuation(plan_path, research, archive, now=DECIDED)
    second = record_decision(preview, note(), decisions, research_snapshots=[research], previous=first,
                             valuation_snapshot=revised, now=DECIDED + timedelta(minutes=1))
    assert json.loads(first.read_bytes())["valuation"]["sha256"] == original.stem
    assert json.loads(second.read_bytes())["valuation"]["sha256"] == revised.stem
    result = verify_revisions(second, research_archive=research.parent, valuation_archive=archive)
    assert result["valuation_snapshots_verified"] == 2
    original.unlink()
    with pytest.raises(ValueError, match="VALUATION_SNAPSHOT_UNAVAILABLE"):
        verify_revisions(second, research_archive=research.parent, valuation_archive=archive)



def test_input_changes_and_same_symbol_different_research_are_rejected(tmp_path, inputs):
    from v1_2.research_snapshot import build_snapshot

    snapshot, plan = inputs
    research = write_snapshot(snapshot, tmp_path / "research")
    other_snapshot = build_snapshot(snapshot["manifest"], snapshot["report"], snapshot["evidence"],
                                    captured_at=CUTOFF)
    other = write_snapshot(other_snapshot, research.parent)
    archive = tmp_path / "valuation"
    saved = capture_valuation(write(tmp_path / "plan.json", plan), research, archive, now=ARCHIVED)
    with pytest.raises(ValueError, match="VALUATION_REPLAY_RESEARCH_MISMATCH"):
        replay_valuation(saved, other)
    edited = json.loads(saved.read_bytes())
    edited["inputs"]["plan_json"] += " "
    body = json.dumps(edited, ensure_ascii=False).encode()
    forged = archive / f"{sha256(body).hexdigest()}.json"
    forged.write_bytes(body)
    with pytest.raises(ValueError, match="VALUATION_ARCHIVE_INPUT_HASH_MISMATCH"):
        replay_valuation(forged, research)



def test_unknown_model_version_cannot_be_replayed_as_current(tmp_path, inputs):
    snapshot, plan = inputs
    research = write_snapshot(snapshot, tmp_path / "research")
    archive = tmp_path / "valuation"
    saved = capture_valuation(write(tmp_path / "plan.json", plan), research, archive, now=ARCHIVED)
    data = json.loads(saved.read_bytes())
    data["report"]["model_version"] = "unsupported-model"
    raw = json.dumps(data, ensure_ascii=False).encode()
    candidate = archive / (sha256(raw).hexdigest() + ".json")
    candidate.write_bytes(raw)
    with pytest.raises(ValueError, match="VALUATION_REPLAY_MODEL_VERSION_UNSUPPORTED"):
        replay_valuation(candidate, research)



def test_boolean_cannot_replace_zero_in_saved_assumptions(tmp_path, inputs):
    snapshot, plan = inputs
    research = write_snapshot(snapshot, tmp_path / "research")
    archive = tmp_path / "valuation"
    saved = capture_valuation(write(tmp_path / "plan.json", plan), research, archive, now=ARCHIVED)
    modified = json.loads(saved.read_bytes())
    modified["report"]["assumptions"]["eps_adjustment"]["value"] = False
    raw = json.dumps(modified, ensure_ascii=False).encode()
    forged = archive / (sha256(raw).hexdigest() + ".json")
    forged.write_bytes(raw)
    with pytest.raises(ValueError, match="VALUATION_ARCHIVED_ASSUMPTIONS_MISMATCH"):
        replay_valuation(forged, research)
