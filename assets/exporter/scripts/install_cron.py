#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = []
# ///
"""Install/remove one managed cron entry while preserving the user's other jobs."""
import argparse
from pathlib import Path
import shlex
import subprocess
import sys
import tomllib

BEGIN = "# BEGIN codex-web-backup"
END = "# END codex-web-backup"
root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("--remove", action="store_true")
parser.add_argument("--print", action="store_true", dest="print_only")
args = parser.parse_args()
config = tomllib.loads((root / "backup.toml").read_text())
log = Path(config["output"]) / ".backup" / "cron-startup.log"
log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
command = shlex.join([config["node"], str(root / "scripts" / "runner.mjs"), "--config", str(root / "backup.toml"), "run", "--quiet"])
job = f"17 * * * * {command} >>{shlex.quote(str(log))} 2>&1"
if args.print_only:
    print(job)
    raise SystemExit(0)
current = subprocess.run(["/usr/bin/crontab", "-l"], capture_output=True, text=True)
if current.returncode and "no crontab" not in current.stderr.lower():
    raise SystemExit("Cannot read crontab; no changes made: " + current.stderr.strip())
lines, inside = [], False
for line in current.stdout.splitlines():
    if line == BEGIN:
        if inside:
            raise SystemExit("Malformed managed cron block")
        inside = True
    elif line == END:
        if not inside:
            raise SystemExit("Malformed managed cron block")
        inside = False
    elif not inside:
        lines.append(line)
if inside:
    raise SystemExit("Unclosed managed cron block")
if not args.remove:
    lines += [BEGIN, job, END]
updated = "\n".join(lines).rstrip() + "\n"
if updated != current.stdout:
    subprocess.run(["/usr/bin/crontab", "-"], input=updated, text=True, check=True)
print("Removed backup cron entry" if args.remove else "Installed: every hour at minute 17 (local time)")
