"""Reusable isolated upstream HTTP fixture for local end-to-end tests."""
import os
from pathlib import Path
import re
import subprocess
from time import monotonic, sleep

import pytest


@pytest.fixture
def upstream_api(tmp_path):
    if not os.getenv("VIBE_TEST_UPSTREAM_HOME"):
        if os.getenv("CI", "").lower() == "true":
            pytest.fail("CI requires VIBE_TEST_UPSTREAM_HOME for upstream integration tests")
        pytest.skip("requires installed upstream Node application")
    upstream = Path(os.environ["VIBE_TEST_UPSTREAM_HOME"]).resolve()
    data_root = tmp_path / "upstream"
    env = os.environ.copy()
    env.pop("VRA_API_TOKEN", None)
    env.update(VRA_DATA_ROOT=str(data_root), VRA_SCHEDULER="off")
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
