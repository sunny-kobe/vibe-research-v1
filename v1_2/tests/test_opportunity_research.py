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
