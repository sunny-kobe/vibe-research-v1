"""Render user-level launchd and systemd service configurations."""
import argparse
from html import escape
from pathlib import Path


def systemd_value(value):
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    escaped = escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return f'"{escaped}"'


def render_systemd(root, python):
    root = Path(root).resolve()
    return f"""[Unit]
Description=Vibe Research local monitor supervisor

[Service]
Type=simple
ExecStart=:{systemd_value(root / 'scripts' / 'vibe')} supervise
Environment={systemd_value(f'VIBE_RESEARCH_PYTHON={python}')}
Environment=VIBE_NOTIFY_CHANNEL=off
Environment={systemd_value(f"VIBE_MONITOR_DB={root / 'work' / 'v1_2' / 'monitor.sqlite3'}")}
Environment={systemd_value(f"VIBE_MONITOR_REPORT={root / 'outputs' / 'v1_2' / 'latest.json'}")}
Environment={systemd_value(f"VIBE_LEDGER_PATH={root / '.local' / 'ledger.json'}")}
StandardOutput=journal
StandardError=journal
Restart=on-failure
RestartSec=15
KillMode=control-group

[Install]
WantedBy=default.target
"""


def xml_element(tag, value, indent="    "):
    if tag.endswith("/"):
        return f"{indent}<{tag}>"
    return f"{indent}<{tag}>{escape(str(value))}</{tag}>"


def render_launchd(root, python):
    root = Path(root).resolve()
    script = root / "scripts" / "vibe"
    log = root / "work" / "v1_2" / "supervisor.log"
    environment = {
        "VIBE_RESEARCH_PYTHON": python,
        "VIBE_NOTIFY_CHANNEL": "off",
        "VIBE_MONITOR_DB": root / "work" / "v1_2" / "monitor.sqlite3",
        "VIBE_MONITOR_REPORT": root / "outputs" / "v1_2" / "latest.json",
        "VIBE_LEDGER_PATH": root / ".local" / "ledger.json",
    }
    lines = ["<?xml version=\"1.0\" encoding=\"UTF-8\"?>", "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">", "<plist version=\"1.0\">", "<dict>"]
    lines.append(xml_element("key", "Label", "    "))
    lines.append(xml_element("string", "com.sunny-kobe.vibe-research-monitor", "    "))
    lines.append(xml_element("key", "ProgramArguments", "    "))
    lines.extend(["    <array>", xml_element("string", script, "        "), xml_element("string", "supervise", "        "), "    </array>"])
    lines.append(xml_element("key", "WorkingDirectory", "    "))
    lines.append(xml_element("string", root, "    "))
    lines.append(xml_element("key", "EnvironmentVariables", "    "))
    lines.append("    <dict>")
    for key, value in environment.items():
        lines.append(xml_element("key", key, "        "))
        lines.append(xml_element("string", value, "        "))
    lines.extend(["    </dict>", xml_element("key", "RunAtLoad", "    "), xml_element("true/", "", "    "),
                   xml_element("key", "KeepAlive", "    "), xml_element("true/", "", "    "),
                   xml_element("key", "StandardOutPath", "    "), xml_element("string", log, "    "),
                   xml_element("key", "StandardErrorPath", "    "), xml_element("string", log, "    "), "</dict>", "</plist>", ""])
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("format", choices=["systemd", "launchd"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--python", required=True)
    args = parser.parse_args(argv)
    if args.format == "systemd":
        print(render_systemd(args.root, args.python), end="")
    else:
        print(render_launchd(args.root, args.python), end="")


if __name__ == "__main__":
    main()
