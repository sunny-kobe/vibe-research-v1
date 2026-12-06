"""Supervise the local monitor process and recover process-level failures."""
import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time

from .monitor import health_snapshot
from .state import read_summary


ROOT = Path(__file__).resolve().parents[1]


def child_args(args):
    command = [sys.executable, "-m", "v1_2.monitor", "run"]
    for flag, value in (
        ("--config", args.config), ("--db", args.db), ("--report", args.report),
        ("--ledger", args.ledger), ("--holdings-view", args.holdings_view),
        ("--accounts-snapshot", args.accounts_snapshot), ("--decision-archive", args.decision_archive),
        ("--channel", args.channel),
    ):
        if value:
            command.extend((flag, value))
    return command


def health_state(db_path, max_age_seconds):
    report = read_summary(db_path)
    return health_snapshot(report, datetime.now(timezone.utc), max_age_seconds)


def heartbeat_failure(db_path, child_age, startup_grace, max_age):
    # An inherited round can already be stale when a replacement starts.
    if child_age < max(startup_grace, max_age):
        return None
    try:
        health = health_state(db_path, max_age)
    except (OSError, sqlite3.DatabaseError, ValueError):
        return "unreadable heartbeat"
    if health["heartbeat_age_seconds"] is None:
        return "missing heartbeat"
    if health["health_status"] == "STALE":
        return "stale heartbeat"
    return None


def terminate(process, timeout):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=timeout)


def run(args):
    stop_requested = False

    def stop(*_):
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    started_at = time.monotonic()
    restarts = 0
    process = None
    while not stop_requested:
        process = subprocess.Popen(child_args(args), cwd=ROOT)
        child_started = time.monotonic()
        print(f"supervisor started monitor pid={process.pid}", file=sys.stderr, flush=True)
        while not stop_requested:
            exit_code = process.poll()
            if exit_code is not None:
                if args.max_runtime_seconds and time.monotonic() - started_at >= args.max_runtime_seconds:
                    return 0
                restarts += 1
                if restarts > args.max_restarts:
                    print(f"supervisor stopped after {restarts - 1} restarts, exit={exit_code}",
                          file=sys.stderr, flush=True)
                    return 1
                print(f"supervisor restarting after monitor exit={exit_code}", file=sys.stderr, flush=True)
                time.sleep(args.restart_backoff_seconds)
                break

            if args.max_runtime_seconds and time.monotonic() - started_at >= args.max_runtime_seconds:
                terminate(process, args.terminate_timeout_seconds)
                return 0

            failure = heartbeat_failure(args.db, time.monotonic() - child_started,
                                        args.startup_grace_seconds, args.health_max_age_seconds)
            if failure:
                print(f"supervisor detected {failure} in monitor pid={process.pid}", file=sys.stderr, flush=True)
                terminate(process, args.terminate_timeout_seconds)
                restarts += 1
                if restarts > args.max_restarts:
                    print(f"supervisor stopped after {args.max_restarts} restarts", file=sys.stderr, flush=True)
                    return 1
                time.sleep(args.restart_backoff_seconds)
                break
            time.sleep(args.poll_seconds)

    if process is not None:
        terminate(process, args.terminate_timeout_seconds)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=os.getenv("VIBE_MONITOR_CONFIG"))
    parser.add_argument("--db", default=os.getenv("VIBE_MONITOR_DB", str(ROOT / "work" / "v1_2" / "monitor.sqlite3")))
    parser.add_argument("--report", default=os.getenv("VIBE_MONITOR_REPORT", str(ROOT / "outputs" / "v1_2" / "latest.json")))
    parser.add_argument("--ledger", default=os.getenv("VIBE_LEDGER_PATH"))
    parser.add_argument("--holdings-view", default=os.getenv("VIBE_HOLDINGS_VIEW"))
    parser.add_argument("--accounts-snapshot", default=os.getenv("VIBE_ACCOUNTS_SNAPSHOT"))
    parser.add_argument("--decision-archive", default=os.getenv("VIBE_DECISION_ARCHIVE"))
    parser.add_argument("--channel", choices=["off", "lark", "lark-webhook", "telegram", "macos"],
                        default=os.getenv("VIBE_NOTIFY_CHANNEL", "off"))
    parser.add_argument("--poll-seconds", type=float, default=5)
    parser.add_argument("--startup-grace-seconds", type=float, default=30)
    parser.add_argument("--health-max-age-seconds", type=float, default=180)
    parser.add_argument("--restart-backoff-seconds", type=float, default=5)
    parser.add_argument("--terminate-timeout-seconds", type=float, default=15)
    parser.add_argument("--max-restarts", type=int, default=3)
    parser.add_argument("--max-runtime-seconds", type=float)
    args = parser.parse_args(argv)
    raise SystemExit(run(args))


if __name__ == "__main__":
    main()
