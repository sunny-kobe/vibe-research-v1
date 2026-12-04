from datetime import datetime, timezone
import json
import subprocess
import sys
from time import monotonic, sleep

import pytest

from v1_2.opportunity_research import plan_research


def write_pool(path, classification="RESEARCH"):
    path.write_text(json.dumps({"version": 1, "items": [{
        "symbol": "159915", "priority": 2, "discovered_at": "2026-12-01T00:00:00+08:00",
        "classification": classification, "basis": "local basis", "thesis": "local hypothesis",
        "counterevidence": "local counterevidence", "next_task": "review the disclosure",
        "entry_condition": "research review", "exit_condition": "evidence reverses",
        "source_refs": ["local evidence"],
    }]}), encoding="utf-8")


def test_research_plan_is_deterministic_and_requires_review(tmp_path):
    pool = tmp_path / "pool.json"
    write_pool(pool)
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    first = plan_research(pool, "159915", now)
    assert first == plan_research(pool, "159915", now)
    assert first["request"]["market"] == "CN"
    assert first["request"]["no_agent"] is True
    assert first["run_id"] != plan_research(pool, "159915", now, revision=2)["run_id"]
    assert first["run_id"] != plan_research(pool, "159915", now, with_agent=True)["run_id"]
    assert "local hypothesis" not in json.dumps(first)
    write_pool(pool, "WATCH")
    with pytest.raises(ValueError, match="REVIEWED_RESEARCH_OPPORTUNITY_REQUIRED"):
        plan_research(pool, "159915", now)


@pytest.mark.parametrize("upstream_api", ["stub_research_worker"], indirect=True)
def test_cli_uses_upstream_research_queue_without_duplicate_runs(tmp_path, upstream_api):
    port, token = upstream_api
    pool = tmp_path / "pool.json"
    write_pool(pool)

    def invoke(action):
        result = subprocess.run([sys.executable, "-m", "v1_2.opportunity_research", action, str(pool),
                                 "159915", "--token-file", str(token), "--port", str(port)],
                                text=True, capture_output=True, timeout=10)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    before = invoke("status")
    assert before["action"] == "NOT_SUBMITTED"
    accepted = invoke("submit")
    assert accepted == {"action": "SUBMITTED", "mode": "evidence_only",
                        "run_id": before["run_id"], "status": "accepted"}
    deadline = monotonic() + 5
    while True:
        final = invoke("status")
        if final["finished_at"]:
            break
        assert monotonic() < deadline
        sleep(0.05)
    assert final["status"] == "incomplete" and final["evidence_count"] == 3
    assert final["report_file_present"] is False
    assert invoke("submit") == final
    assert len(list((token.parent / "runs").iterdir())) == 1


def test_cli_archives_only_the_matching_validated_run(tmp_path, upstream_api):
    port, token = upstream_api
    pool = tmp_path / "pool.json"
    write_pool(pool)
    plan = plan_research(pool, "159915", datetime.now(timezone.utc), with_agent=True)
    run_id = plan["run_id"]
    folder = token.parent / "runs" / run_id
    folder.mkdir(parents=True)
    finish = "2026-12-01T03:00:00Z"
    manifest = {"run_id": run_id, "symbol": "512480", "market": "CN", "status": "complete",
                "finished_at": finish, "exit_code": 0, "gate": {"ok": True}, "test_scenario": False,
                "final_errors": []}
    (folder / "report.md").write_text("synthetic validated report\n")
    (folder / "evidence.json").write_text(json.dumps([{"field": "fund_nav", "fetched_at": finish, "value": 1}]))
    archive = tmp_path / "archive"
    command = [sys.executable, "-m", "v1_2.opportunity_research", "archive", str(pool), "159915",
               "--with-agent", "--token-file", str(token), "--port", str(port), "--archive", str(archive)]
    (folder / "manifest.json").write_text(json.dumps(manifest))
    wrong_symbol = subprocess.run(command, capture_output=True, text=True, timeout=10)
    assert wrong_symbol.returncode == 1
    assert "OPPORTUNITY_RESEARCH_SNAPSHOT_MISMATCH" in wrong_symbol.stderr
    assert not archive.exists()

    manifest["symbol"] = "159915"
    (folder / "manifest.json").write_text(json.dumps(manifest))
    result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
    summary = json.loads(result.stdout)
    assert summary["action"] == "ARCHIVED" and summary["evidence_count"] == 1
    assert summary["opportunity_sha256"] == plan["opportunity_sha256"]
    assert (archive / (summary["research_sha256"] + ".json")).is_file()
    assert "synthetic validated report" not in result.stdout
