"""Reusable isolated upstream HTTP fixture for local end-to-end tests."""
import os
from pathlib import Path
import re
from shutil import copytree
import subprocess
from time import monotonic, sleep

import pytest


@pytest.fixture
def upstream_api(tmp_path, request):
    if not os.getenv("VIBE_TEST_UPSTREAM_HOME"):
        if os.getenv("CI", "").lower() == "true":
            pytest.fail("CI requires VIBE_TEST_UPSTREAM_HOME for upstream integration tests")
        pytest.skip("requires installed upstream Node application")
    upstream = Path(os.environ["VIBE_TEST_UPSTREAM_HOME"]).resolve()
    data_root = tmp_path / "upstream"
    env = os.environ.copy()
    env.pop("VRA_API_TOKEN", None)
    env.pop("VRA_REPO_ROOT", None)
    env.update(VRA_DATA_ROOT=str(data_root), VRA_SCHEDULER="off")
    if getattr(request, "param", None) == "stub_research_worker":
        worker_root = tmp_path / "worker-root"
        script = worker_root / "orchestrator" / "src" / "run.ts"
        script.parent.mkdir(parents=True)
        copytree(upstream / "datasources", worker_root / "datasources")
        script.write_text("""
import fs from 'node:fs';
import path from 'node:path';
const args = process.argv.slice(2);
const id = args[args.indexOf('--run-id') + 1];
if (!args.includes('--no-agent')) process.exit(1);
fs.writeFileSync(path.join(process.env.VRA_DATA_ROOT, 'runs', id, 'manifest.json'),
  JSON.stringify({run_id:id, status:'incomplete', exit_code:2, finished_at:new Date().toISOString(),
    final_errors:[], gate:{ok:true}, evidence_count:3, test_scenario:true}));
""", encoding="utf-8")
        env["VRA_REPO_ROOT"] = str(worker_root)
    log = tmp_path / "upstream.log"
    with log.open("w") as stream:
        server = subprocess.Popen(["node", "orchestrator/src/api.ts", "--port", "0"],
                                  cwd=upstream, env=env, stderr=stream, stdout=stream)
        try:
            deadline = monotonic() + 8
            while not (match := re.search(r"listening http://127\.0\.0\.1:(\d+)", log.read_text())):
                assert monotonic() < deadline and server.poll() is None, "isolated upstream failed to listen"
                sleep(0.05)
            port = int(match[1])
            token_file = data_root / "api.token"
            yield port, token_file
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)
