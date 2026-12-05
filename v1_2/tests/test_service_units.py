import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def run_unit(format_name, tmp_path):
    result = subprocess.run([
        sys.executable, "-m", "v1_2.service_units", format_name,
        "--root", str(tmp_path / "vibe research %"), "--python", str(tmp_path / "python runtime"),
    ], cwd=ROOT, text=True, capture_output=True, check=True)
    return result.stdout


def test_systemd_unit_binds_generated_runtime_paths(tmp_path):
    output = run_unit("systemd", tmp_path)
    root = tmp_path.resolve() / "vibe research %%"
    assert f'ExecStart=:"{root}/scripts/vibe" supervise' in output
    assert f'Environment="VIBE_RESEARCH_PYTHON={tmp_path}/python runtime"' in output
    assert f'Environment="VIBE_MONITOR_DB={root}/work/v1_2/monitor.sqlite3"' in output
    assert "StandardOutput=journal" in output
    assert "StandardError=journal" in output
    assert "VIBE_NOTIFY_CHANNEL=off" in output
    assert "Restart=on-failure" in output


def test_launchd_plist_is_valid_xml_and_keeps_notifications_off(tmp_path):
    import plistlib
    output = run_unit("launchd", tmp_path).encode()
    parsed = plistlib.loads(output)
    assert parsed["ProgramArguments"][-1] == "supervise"
    assert parsed["EnvironmentVariables"]["VIBE_NOTIFY_CHANNEL"] == "off"
