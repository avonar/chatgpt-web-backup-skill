#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = []
# ///
"""Offline Hermes controller; never opens the protected desktop bridge."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
import time
from urllib.parse import quote

if sys.version_info < (3, 11):
    raise SystemExit("Python 3.11+ is required")

SKILL_ROOT = Path(__file__).resolve().parents[1]
EXPORTER = SKILL_ROOT / "assets" / "exporter"
sys.path.insert(0, str(EXPORTER / "src"))

from codex_web_backup.backup import config_from, run
from codex_web_backup.service import enqueue

LIVE_CONFIG = Path.home() / "petprojects" / "codex-web-backup" / "backup.toml"


def read_object(path: Path) -> dict:
    if not path.exists():
        return {}
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def worker_status(private: Path, *, now: float | None = None) -> dict:
    raw = read_object(private / "service.json")
    now = time.time() if now is None else now
    heartbeat = raw.get("heartbeat_at", 0)
    valid_time = (isinstance(heartbeat, (int, float)) and not isinstance(heartbeat, bool)
                  and math.isfinite(heartbeat) and heartbeat > 0)
    age = now - heartbeat if valid_time else None
    fresh = age is not None and 0 <= age <= 45
    pid = raw.get("pid")
    exists = False
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        try:
            os.kill(pid, 0)
            exists = True
        except (ProcessLookupError, PermissionError):
            pass
    return {"running": raw.get("alive") is True and fresh and exists,
            "pid": pid, "heartbeat_age_seconds": round(age, 2) if age is not None else None,
            "pid_exists": exists, "heartbeat_fresh": fresh,
            "running_backup": raw.get("running_backup") is True,
            "bridge_authorization_verified": False}


def failure_links(state: dict) -> list[dict]:
    host = state.get("host_id")
    if state.get("failures") and not host:
        raise ValueError("No host_id in backup state; cannot build unambiguous Codex links")
    links = []
    for chat_id, failure in state.get("failures", {}).items():
        row = state.get("catalog", {}).get(chat_id, {})
        url = f"codex://threads/{quote(chat_id, safe='')}?hostId={quote(host, safe='')}"
        links.append({"id": chat_id, "title": row.get("title") or chat_id,
                      "kind": failure.get("kind", "unknown"), "url": url})
    return links


def status(config: dict) -> dict:
    private = Path(config["output"]) / ".backup"
    state = read_object(private / "state.json")
    return {"output": config["output"], "proxy": config["proxy"],
            "known_chats": len(state.get("catalog", {})),
            "saved_chats": len(state.get("chats", {})),
            "problem_chats": len(state.get("failures", {})),
            "worker": worker_status(private), "pending": read_object(private / "pending.json"),
            "last_run": read_object(private / "last-run.json"),
            "coverage": "Known desktop IDs and archived chats; full account coverage is not established"}


def request(config: dict, *, queue_offline=False, retry_failed=False, limit=None) -> tuple[dict, int]:
    worker = worker_status(Path(config["output"]) / ".backup")
    if not worker["running"] and not queue_offline:
        return {"queued": False, "export_completed": False, "worker": worker,
                "error": "No active Codex-owned worker. Start it inside Codex, or explicitly use --queue-offline."}, 3
    result = enqueue(config, retry_failed=retry_failed, limit=limit)
    return {**result, "export_completed": False, "worker": worker,
            "state": "queued" if worker["running"] else "waiting_for_codex_worker"}, 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path,
                        default=LIVE_CONFIG if LIVE_CONFIG.is_file() else EXPORTER / "backup.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sub.add_parser("plan")
    links = sub.add_parser("links")
    links.add_argument("--json", action="store_true")
    queued = sub.add_parser("request")
    queued.add_argument("--queue-offline", action="store_true")
    queued.add_argument("--retry-failed", action="store_true")
    queued.add_argument("--limit", type=int)
    args = parser.parse_args(argv)
    if getattr(args, "limit", None) is not None and args.limit < 1:
        parser.error("--limit must be positive")
    try:
        config = config_from(args.config)
        code = 0
        if args.command == "status":
            result = status(config)
        elif args.command == "plan":
            # dry_run returns before connecting, archive discovery or state commit.
            result = run(config, dry_run=True)
            code = int(bool(result.get("error")))
        elif args.command == "request":
            result, code = request(config, queue_offline=args.queue_offline,
                                   retry_failed=args.retry_failed, limit=args.limit)
        else:
            state = read_object(Path(config["output"]) / ".backup" / "state.json")
            result = failure_links(state)
            if not args.json:
                for i, link in enumerate(result, 1):
                    title = link["title"].replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
                    title = " ".join(title.splitlines())
                    print(f"{i}. [{title}]({link['url']}) — {link['kind']}")
                if not result:
                    print("No problem chats recorded in local backup state.")
                return 0
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return code
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
