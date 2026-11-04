from __future__ import annotations

import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .backup import config_from, local_catalog, run, verify_proxy
from .mcp import connect
from .service import enqueue, serve


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Incremental ChatGPT backup through the desktop app")
    parser.add_argument("--config", type=Path, default=Path(__file__).resolve().parents[2] / "backup.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    backup = sub.add_parser("run")
    backup.add_argument("--limit", type=int)
    backup.add_argument("--retry-failed", action="store_true")
    backup.add_argument("--refresh-archives", action="store_true")
    backup.add_argument("--quiet", action="store_true")
    sub.add_parser("plan", help="Read the local catalog only; zero network requests")
    sub.add_parser("doctor", help="Check proxy, catalog, and signed local MCP transport")
    sub.add_parser("status")
    queued = sub.add_parser("enqueue", help="Queue one local backup request; safe to invoke from system cron")
    queued.add_argument("--quiet", action="store_true")
    queued.add_argument("--retry-failed", action="store_true")
    queued.add_argument("--limit", type=int)
    sub.add_parser("serve", help="Application-owned queue worker; launched by the project MCP server")
    args = parser.parse_args(argv)
    config = config_from(args.config)
    private = Path(config["output"]) / ".backup"
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = RotatingFileHandler(private / "run.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger("codex-web-backup").addHandler(handler)
    logging.getLogger("codex-web-backup").setLevel(logging.INFO)
    if args.command == "enqueue":
        if args.limit is not None and args.limit < 1:
            parser.error("--limit must be positive")
        result = enqueue(config, retry_failed=args.retry_failed, limit=args.limit)
        if not args.quiet:
            print(json.dumps(result))
        return 0
    if args.command == "serve":
        serve(args.config)
        return 0
    if args.command == "status":
        path = private / "last-run.json"
        print(path.read_text() if path.exists() else '{"status":"not run yet"}')
        return 0
    if args.command == "doctor":
        try:
            verify_proxy(config)
            records, sync = local_catalog(config)
            client = connect(config)
            client.close()
            result = {"proxy_config_matches": True, "signed_desktop_bridge": True,
                      "local_web_chats": len(records), "catalog_sync": sync}
        except Exception as error:
            result = {"error": str(error)}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int("error" in result)
    if args.command == "plan":
        result = run(config, dry_run=True)
    else:
        if args.limit is not None and args.limit < 1:
            parser.error("--limit must be positive")
        result = run(config, limit=args.limit, retry_failed=args.retry_failed,
                     force_archives=args.refresh_archives)
    if not getattr(args, "quiet", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("error"):
        return 1
    if result.get("incomplete_chats", 0):
        return 2
    return 0
