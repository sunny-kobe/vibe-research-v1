from datetime import datetime, timedelta
import json

import pytest

from v1_2.decision import record_decision, verify_revisions
from v1_2.research_snapshot import build_snapshot, compare_snapshots, read_snapshot, write_snapshot


DONE = "2026-11-29T10:00:00+08:00"
CAPTURED = datetime.fromisoformat("2026-11-30T09:00:00+08:00")
DECIDED = datetime.fromisoformat("2026-12-01T09:00:00+08:00")


def batch():
    manifest = {"run_id": "research-fixture", "symbol": "159915", "market": "CN", "status": "incomplete",
                "finished_at": DONE, "exit_code": 2, "gate": {"ok": True}, "test_scenario": False,
                "final_errors": []}
    report = {"run_id": "research-fixture", "run_status": "incomplete", "availability": "ready",
              "report": "synthetic report content", "appendix": None}
    evidence = {"run_id": "research-fixture", "total": 2,
                "items": [{"field": "fund_nav", "source": "synthetic", "value": 1}]}
    return manifest, report, evidence


def test_incomplete_run_and_capped_evidence_are_independent(tmp_path):
    archive = tmp_path / "evidence"
    snapshot = build_snapshot(*batch(), captured_at=CAPTURED)
    path = write_snapshot(snapshot, archive)
    loaded, meta = read_snapshot(path)
    assert loaded["report"]["report"] == "synthetic report content"
    assert meta["run_status"] == "incomplete"
    assert meta["evidence_scope"] == "CAPPED"
    assert meta["evidence_count"] == 1
    assert "report" not in meta
    assert path.stat().st_mode & 0o777 == 0o600
    path.write_text(path.read_text() + " ")
    with pytest.raises(ValueError, match="RESEARCH_SNAPSHOT_HASH_MISMATCH"):
        read_snapshot(path)


def test_compare_archives_aligns_source_and_period_and_flags_unusable_evidence(tmp_path):
    def archive(run, finish, entries, *, symbol="159915"):
        manifest, report, evidence = batch()
        instant = datetime.fromisoformat(finish)
        manifest.update(run_id=run, finished_at=finish, symbol=symbol, evidence_count=len(entries))
        report.update(run_id=run)
        evidence.update(run_id=run, items=entries, total=len(entries))
        return write_snapshot(build_snapshot(manifest, report, evidence, captured_at=instant + timedelta(hours=2)),
                              tmp_path)

    quote = {"id": "original", "field": "fund_nav", "period": "2026-11-29", "source": "provider-a",
             "unit": "元", "value": 1, "fetched_at": "2026-11-29T12:30:00+08:00"}
    early = "2026-11-29T13:00:00+08:00"
    late = "2026-11-29T15:00:00+08:00"
    previous = [quote, quote | {"id": "old-pb", "field": "pb"}]
    revised = [quote | {"id": "updated", "value": 2},
               quote | {"id": "separate-source", "source": "provider-b", "value": 3},
               quote | {"id": "late-row", "field": "calendar", "fetched_at": "2026-11-29T15:10:00+08:00"},
               quote | {"id": "conflict-a", "field": "pe"},
               quote | {"id": "conflict-b", "field": "pe", "value": 3}]
    old = archive("before", early, previous)
    new = archive("after", late, revised)
    result = compare_snapshots(old, new)
    assert result["status"] == "PARTIAL"
    assert result["counts"] == {"changed": 1, "added": 1, "removed": 1, "unchanged": 0}
    assert result["unmatched_rows"] == {"earlier": 0, "later": 1}
    assert result["conflicts"][0]["later_ids"] == ["conflict-a", "conflict-b"]
    change = next(row for row in result["changes"] if row["kind"] == "changed")
    assert change["earlier"]["value"] == 1 and change["later"]["value"] == 2
    with pytest.raises(ValueError, match="RESEARCH_COMPARISON_REQUIRES_ORDERED_RUNS"):
        compare_snapshots(new, old)
    with pytest.raises(ValueError, match="RESEARCH_COMPARISON_SUBJECT_MISMATCH"):
        compare_snapshots(old, archive("other", late, revised, symbol="512480"))


@pytest.mark.parametrize(("patch", "error"), [
    ({"test_scenario": True}, "SYNTHETIC_RESEARCH_EXCLUDED"),
    ({"gate": {"ok": False}}, "RESEARCH_FINAL_VALIDATION_REQUIRED"),
    ({"final_errors": ["wrong value"]}, "RESEARCH_FINAL_VALIDATION_REQUIRED"),
    ({"finished_at": "2026-12-01T10:00:00+08:00"}, "RESEARCH_COMPLETES_AFTER_CAPTURE"),
])
def test_provenance_failures_block_archive(patch, error):
    manifest, report, evidence = batch()
    manifest.update(patch)
    with pytest.raises(ValueError, match=error):
        build_snapshot(manifest, report, evidence, captured_at=CAPTURED)


def test_decision_binds_snapshot_before_recorded_time_and_validates_history(tmp_path):
    archive = tmp_path / "research"
    saved = write_snapshot(build_snapshot(*batch(), captured_at=CAPTURED), archive)
    preview = tmp_path / "preview.json"
    preview.write_text(json.dumps({"version": 1, "symbol": "159915", "track": "strategic",
                                   "status": "BLOCKED", "execution": "HYPOTHETICAL"}))
    note = {"action": "WAIT", "reason": "Test", "thesis": "Test", "valuation_condition": "Test",
            "expected_return_basis": "Unverified", "opportunity_cost_vs_voo_qqqm": "Unverified",
            "assumptions": ["sample"], "counterevidence": ["sample"], "kill_criteria": ["sample"],
            "source_refs": ["sample"], "next_review_date": "2026-12-02"}

    snapshot = build_snapshot(*batch(), captured_at=DECIDED)
    late = write_snapshot(snapshot, archive)
    with pytest.raises(ValueError, match="RESEARCH_SNAPSHOT_AFTER_DECISION"):
        record_decision(preview, note, tmp_path / "decisions", research_snapshots=[late], now=CAPTURED)
    record = record_decision(preview, note, tmp_path / "decisions", research_snapshots=[saved], now=DECIDED)
    stored = json.loads(record.read_bytes())
    assert stored["research"][0]["sha256"] == saved.stem
    assert stored["review"]["status"] == "BLOCKED"
    assert "synthetic report content" not in record.read_text()
    assert verify_revisions(record, research_archive=archive)["research_snapshots_verified"] == 1
    revised_batch = batch()
    revised_batch[1]["report"] = "synthetic changed source version"
    latest = write_snapshot(build_snapshot(*revised_batch, captured_at=DECIDED + timedelta(minutes=1)), archive)
    revision = record_decision(preview, note, tmp_path / "decisions", research_snapshots=[latest],
                               previous=record, now=DECIDED + timedelta(minutes=2))
    assert verify_revisions(revision, research_archive=archive)["research_snapshots_verified"] == 2
    assert json.loads(record.read_bytes())["research"][0]["sha256"] == saved.stem
    assert json.loads(revision.read_bytes())["research"][0]["sha256"] == latest.stem

    saved.unlink()
    with pytest.raises(ValueError, match="RESEARCH_SNAPSHOT_UNAVAILABLE"):
        verify_revisions(revision, research_archive=archive)


def test_reject_reference_to_different_subject(tmp_path):
    from v1_2.research_snapshot import decision_reference

    snapshot = write_snapshot(build_snapshot(*batch(), captured_at=CAPTURED), tmp_path)
    with pytest.raises(ValueError, match="RESEARCH_SNAPSHOT_SUBJECT_MISMATCH"):
        decision_reference(snapshot, "NVDA", DECIDED)


def test_upstream_http_capture_cli_binds_report_and_rejects_unvalidated_draft(tmp_path, upstream_api):
    import subprocess
    from sys import executable

    port, token_file = upstream_api
    manifest, _, evidence = batch()
    folder = token_file.parent / "runs" / manifest["run_id"]
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps(manifest))
    (folder / "report.md").write_text("synthetic validated report\n")
    (folder / "evidence.json").write_text(json.dumps(evidence["items"]))
    archive = tmp_path / "research"
    cmd = [executable, "-m", "v1_2.research_snapshot", "capture", manifest["run_id"],
           "--token-file", str(token_file), "--port", str(port), "--archive", str(archive)]
    captured = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=10)
    meta = json.loads(captured.stdout)
    assert meta["run_status"] == "incomplete"
    assert meta["evidence_scope"] == "COMPLETE"
    assert meta["evidence_count"] == 1
    assert "synthetic validated report" not in captured.stdout
    assert read_snapshot(archive / (meta["sha256"] + ".json"))[0]["report"]["report"] == "synthetic validated report\n"

    manifest["final_errors"] = ["synthetic validation failure"]
    (folder / "manifest.json").write_text(json.dumps(manifest))
    rejected = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    assert rejected.returncode == 1
    assert "RESEARCH_FINAL_VALIDATION_REQUIRED" in rejected.stderr
    assert len(list(archive.glob("*.json"))) == 1



def test_retrieval_times_flag_ambiguity_and_reject_future_evidence():
    manifest, report, evidence = batch()
    evidence["items"].append({"fetched_at": "2026-11-30T07:00:00+08:00"})
    snapshot = build_snapshot(manifest, report, evidence, captured_at=CAPTURED)
    assert snapshot["metadata"]["evidence_unknown_fetch_time"] == 1
    assert snapshot["metadata"]["evidence_fetched_after_completion"] == 1
    evidence["items"][1]["fetched_at"] = "2026-11-30T10:00:00+08:00"
    with pytest.raises(ValueError, match="RESEARCH_EVIDENCE_FETCHED_AFTER_CAPTURE"):
        build_snapshot(manifest, report, evidence, captured_at=CAPTURED)
