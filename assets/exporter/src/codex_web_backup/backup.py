from __future__ import annotations

import fcntl
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
import tomllib

from .mcp import BridgeError, ToolError, connect
from .storage import Store, VERSION_TOLERANCE, atomic_write, iso, json_text, timestamp, truncated

LOG = logging.getLogger("codex-web-backup")
CHAT_ID = re.compile(r"^[A-Za-z0-9-]{1,100}$")


def config_from(path: Path) -> dict:
    config = tomllib.loads(path.read_text())
    if not config.get("proxy", "").startswith(("http://", "https://")):
        raise ValueError("An explicit proxy is required")
    return config


def verify_proxy(config: dict):
    """The network request is made by the app, not the local MCP process."""
    app = tomllib.loads(Path(config["codex_config"]).read_text())
    actual = app.get("network", {}).get("proxy_url", "").rstrip("/")
    if actual != config["proxy"].rstrip("/"):
        raise BridgeError("App proxy does not match backup proxy. Set network.proxy_url in Codex and restart the app")


def local_catalog(config: dict) -> tuple[list[dict], dict]:
    path = Path(config["catalog_db"]).resolve()
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        hosts = connection.execute("SELECT host_id FROM local_thread_catalog_hosts WHERE host_kind = 'chatgpt'").fetchall()
        host = config.get("host_id")
        if host is None:
            if len(hosts) != 1:
                raise ValueError("Set host_id in backup.toml when more than one ChatGPT account is indexed")
            host = hosts[0][0]
        rows = connection.execute("""SELECT thread_id, display_title, source_updated_at, project_id
          FROM local_thread_catalog WHERE host_id = ? AND source_kind = 'chatgpt'
          AND missing_candidate = 0 ORDER BY source_updated_at DESC, thread_id""", (host,)).fetchall()
        sync = connection.execute("SELECT * FROM local_thread_catalog_sync_state WHERE host_id = ?", (host,)).fetchone()
        if not sync or not sync["initial_build_complete"]:
            raise ValueError("Desktop catalog initial synchronization has not finished")
        records = [{"id": row["thread_id"], "title": row["display_title"],
                    "updated_at": float(row["source_updated_at"]), "project_id": row["project_id"],
                    "archived": False, "source": "desktop_catalog"} for row in rows]
        if any(not CHAT_ID.fullmatch(row["id"]) for row in records):
            raise ValueError("Invalid chat identifier in catalog")
        return records, {"host_id": host, "initial_build_complete": True,
                         "watermark_updated_at": sync["watermark_updated_at"],
                         "scope": "desktop recent history (30 days), not the entire account"}
    finally:
        connection.close()


def extra_known_ids(config: dict) -> list[dict]:
    """Recover already-known web IDs from app metadata without probing dates remotely."""
    path = Path(config.get("global_state", ""))
    if not path.is_file():
        return []
    state = json.loads(path.read_text())
    bindings = state.get("electron-persisted-atom-state", {}).get("client-thread-bindings-v1", {})
    ids = {value for key, value in bindings.items() if key.startswith("local-chatgpt:")
           and isinstance(value, str) and CHAT_ID.fullmatch(value)}
    # Zero means unknown content time, not last visit. Once fetched, it is not read again
    # merely because the user revisits the chat. Fresh updates re-enter the main catalog.
    return [{"id": chat_id, "title": chat_id, "updated_at": 0.0, "archived": False,
             "project_id": None, "source": "desktop_known_id"} for chat_id in sorted(ids)]


def read_archived(client, config: dict) -> list[dict]:
    output, cursor, seen = [], None, set()
    while True:
        arguments = {"source": "chatgpt", "limit": 50}
        if cursor:
            arguments["cursor"] = cursor
        page = client.tool("list_archived_threads", arguments)
        if not isinstance(page.get("threads"), list):
            raise BridgeError("Unexpected archive catalog response")
        for row in page["threads"]:
            if row.get("kind") != "chatgpt" or not CHAT_ID.fullmatch(row.get("id", "")):
                raise BridgeError("Unexpected archive catalog entry")
            output.append({"id": row["id"], "title": row.get("title") or row["id"],
                           "updated_at": timestamp(row["updatedAt"]), "archived": True,
                           "project_id": row.get("projectId"), "source": "archive_catalog"})
        cursor = page.get("nextCursor")
        if cursor is None:
            return output
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise BridgeError("Archive pagination did not advance")
        seen.add(cursor)
        time.sleep(config.get("request_delay_seconds", 0.5))


def read_chat(client, record: dict, config: dict) -> dict:
    pages, cursor, seen = [], None, set()
    while True:
        arguments = {"threadId": record["id"], "turnLimit": 10,
                     "maxOutputCharsPerItem": 20000, "includeOutputs": True}
        if cursor:
            arguments["cursor"] = cursor
        page = client.tool("read_thread", arguments)
        if page.get("thread", {}).get("id") != record["id"] or not isinstance(page.get("turns"), list):
            raise BridgeError("Unexpected chat response")
        if page.get("page", {}).get("order") != "newest_first":
            raise BridgeError("Unexpected chat page order")
        pages.append(page)
        more = page["page"].get("hasMore")
        cursor = page["page"].get("nextCursor")
        if more is False and cursor is None:
            break
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise BridgeError("Chat pagination did not advance")
        seen.add(cursor)
        time.sleep(config.get("request_delay_seconds", 0.5))
    turns = {}
    for page in pages:
        for turn in page["turns"]:
            if not turn.get("id"):
                raise BridgeError("Chat turn has no ID")
            if turn["id"] in turns and turns[turn["id"]] != turn:
                raise BridgeError("Chat changed during pagination; try again later")
            turns[turn["id"]] = turn
    ordered = list(reversed(list(turns.values())))
    return {"format": "read_thread", "fetched_at": time.time(),
            "data": {"thread": pages[0]["thread"], "turns": ordered,
                     "attachmentsByPage": [p.get("attachments", []) for p in pages]},
            "raw_pages": pages}


def merge_catalog(store: Store, records: list[dict]):
    priority = {"desktop_known_id": 0, "desktop_catalog": 1, "archive_catalog": 2}
    for record in records:
        previous = store.state["catalog"].get(record["id"])
        # On equal content versions the complete archive listing is authoritative.
        # Equal-version updates within the same source still allow title changes.
        if (previous is None or record["updated_at"] > previous["updated_at"] + VERSION_TOLERANCE
                or (abs(record["updated_at"] - previous["updated_at"]) <= VERSION_TOLERANCE
                    and priority.get(record["source"], 0) >= priority.get(previous["source"], 0))):
            store.state["catalog"][record["id"]] = record


def pending(store: Store, records: list[dict], retry_failed=False) -> list[dict]:
    output = []
    for record in records:
        if store.ready(record):
            continue
        failure = store.state["failures"].get(record["id"])
        if failure and not retry_failed and failure["updated_at"] == record["updated_at"]:
            if failure["kind"] == "truncated" or failure.get("retry_after", 0) > time.time():
                continue
        output.append(record)
    return sorted(output, key=lambda r: r["updated_at"], reverse=True)


def write_status(store: Store, report: dict):
    report["saved_chats"] = len(store.state["chats"])
    report["known_chats"] = len(store.state["catalog"])
    report["incomplete_chats"] = len(store.state["failures"])
    report["coverage"] = "desktop_recent, known bindings, and archived; undiscovered older IDs may be absent"
    atomic_write(store.private / "last-run.json", json_text(report))
    text = "# Состояние резервной копии\n\n"
    text += f"Последняя проверка: {iso(report['started_at'])}.\n\n"
    text += f"Сохранено полностью в рамках read_thread: {report['saved_chats']}. Известно ID: {report['known_chats']}.\n\n"
    text += f"За запуск: выгружено {report.get('downloaded', 0)}, пропущено без изменений {report.get('unchanged', 0)}.\n\n"
    text += "**Покрытие:** локальный каталог Codex за последние 30 дней, ID из служебного состояния приложения и архивные чаты. "
    text += "Старые неархивные чаты, ID которых приложение не выдало, могут отсутствовать. Это не подтверждённая полная копия аккаунта.\n\n"
    text += "Markdown содержит ветку, возвращённую приложением. JSON сохраняет весь ответ инструмента; "
    text += "скрытые ветки, двоичные вложения и удалённые чаты этим API не гарантируются.\n\n"
    if report["incomplete_chats"]:
        text += f"**Неполные/ошибочные чаты: {report['incomplete_chats']}**. Полная предыдущая версия сохраняется.\n\n"
        for chat_id, failure in store.state["failures"].items():
            text += f"- `{chat_id}`: {failure['kind']}\n"
    if report.get("error"):
        text += "\nПоследний запуск завершился ошибкой: " + report["error"] + "\n"
    atomic_write(store.root / "BACKUP-STATUS.md", text)


def run(config: dict, *, dry_run=False, retry_failed=False, limit=None, force_archives=False,
        client_factory=connect) -> dict:
    store = Store(Path(config["output"]))
    with (store.private / "run.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"skipped": "another backup is running"}
        # Reload AFTER acquiring the lock: a previous process may have just committed.
        store = Store(Path(config["output"]))
        started = time.time()
        report = {"started_at": started, "downloaded": 0, "unchanged": 0, "tool_calls": 0}
        client = None
        try:
            records, sync = local_catalog(config)
            previous_host = store.state.get("host_id")
            if previous_host and previous_host != sync["host_id"]:
                raise ValueError("Account changed; use a separate backup directory")
            store.state["host_id"] = sync["host_id"]
            report["catalog_sync"] = sync
            merge_catalog(store, records)
            merge_catalog(store, extra_known_ids(config))
            archive_due = force_archives or started - store.state.get("archive_checked_at", 0) >= config.get("archive_check_seconds", 3600)
            if dry_run:
                plan = pending(store, list(store.state["catalog"].values()), retry_failed)
                return {"known_chats": len(store.state["catalog"]), "to_download": len(plan),
                        "archive_check_due": archive_due, "network_requests": 0,
                        "scope": "local plan only; archive catalog not refreshed"}
            planned = pending(store, list(store.state["catalog"].values()), retry_failed)
            if planned or archive_due:
                verify_proxy(config)
                client = client_factory(config)
            if archive_due:
                archives = read_archived(client, config)
                archived_ids = {row["id"] for row in archives}
                # A complete new listing can confirm unarchive; a stale SQL row
                # with the same content time alone cannot.
                for row in store.state["catalog"].values():
                    if row.get("archived") and row["id"] not in archived_ids:
                        row["archived"] = False
                        row["source"] = "desktop_known_id"
                merge_catalog(store, records)
                merge_catalog(store, archives)
                store.state["archive_checked_at"] = started
            store.checkpoint()
            records = list(store.state["catalog"].values())
            planned = pending(store, records, retry_failed)
            report["unchanged"] = sum(store.ready(row) for row in records)
            for row in records:
                if store.ready(row):
                    store.refresh_metadata(row)
            if limit is not None:
                planned = planned[:limit]
            consecutive_tool_errors = 0
            for record in planned:
                try:
                    document = read_chat(client, record, config)
                    if truncated(document["data"]["turns"]):
                        atomic_write(store.private / "incomplete" / (record["id"] + ".json"), json_text(document))
                        store.state["failures"][record["id"]] = {"updated_at": record["updated_at"],
                                                                   "kind": "truncated", "at": time.time()}
                        store.checkpoint()
                        LOG.warning("Truncated chat retained separately: %s", record["id"])
                    else:
                        actual = document["data"]["thread"]
                        if record["source"] == "desktop_known_id":
                            record = {**record, "title": actual.get("title") or record["title"]}
                        saved = store.save(record, document)
                        merge_catalog(store, [{**record, "updated_at": saved["updated_at"]}])
                        report["downloaded"] += 1
                        LOG.info("Saved %s (%d turns)", record["id"], len(document["data"]["turns"]))
                    consecutive_tool_errors = 0
                except ToolError:
                    consecutive_tool_errors += 1
                    store.state["failures"][record["id"]] = {"updated_at": record["updated_at"],
                        "kind": "unavailable_chat", "at": time.time(), "retry_after": time.time() + 86400}
                    store.checkpoint()
                    LOG.warning("Chat unavailable, retained previous copy: %s", record["id"])
                    if consecutive_tool_errors >= 3:
                        raise BridgeError("Three consecutive chats were unavailable; stopping to avoid repeated errors")
                except (BridgeError, ValueError, OSError) as error:
                    LOG.warning("Chat failure %s: %s (%s)", record["id"], str(error), type(error).__name__)
                    store.state["failures"][record["id"]] = {"updated_at": record["updated_at"],
                        "kind": "fetch_error", "at": time.time(), "retry_after": time.time() + 3600,
                        "reason": str(error)}
                    store.checkpoint()
                    # Stop on transport errors instead of repeating them for every chat.
                    raise BridgeError("Chat retrieval failed; last complete files retained") from error
                time.sleep(config.get("request_delay_seconds", 0.5))
            store.state["last_run_at"] = started
            store.checkpoint()
            report["remaining"] = len(pending(store, records, retry_failed))
        except (BridgeError, ValueError, OSError, sqlite3.Error) as error:
            report["error"] = str(error)
            LOG.error("Backup stopped: %s", error)
        finally:
            if client:
                report["tool_calls"] = client.calls
                try:
                    client.close()
                except (BridgeError, OSError):
                    LOG.warning("MCP cleanup failed after backup; saved files retained")
            if not dry_run:
                store.index()
                write_status(store, report)
        return report
