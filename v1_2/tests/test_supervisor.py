from argparse import Namespace
from pathlib import Path

from v1_2.supervisor import child_args


def test_child_args_reuses_monitor_runtime_configuration(tmp_path):
    args = Namespace(
        config="config.json", db=str(tmp_path / "monitor.sqlite3"), report=str(tmp_path / "report.json"),
        ledger=str(tmp_path / "ledger.json"), holdings_view="holdings.json", accounts_snapshot="accounts.json",
        decision_archive="decisions", channel="off",
    )
    command = child_args(args)
    assert command[:4] == [command[0], "-m", "v1_2.monitor", "run"]
    assert "--db" in command
    assert command[command.index("--db") + 1] == str(tmp_path / "monitor.sqlite3")
    assert command[command.index("--channel") + 1] == "off"
