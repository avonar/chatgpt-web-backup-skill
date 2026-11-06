from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

# The app/catalog may round the same source time differently below a millisecond.
VERSION_TOLERANCE = 0.001


def atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".writing-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def json_text(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def timestamp(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def content_version(document: dict) -> float:
    value = document["data"]["thread"].get("updatedAt")
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        raise ValueError("Chat response has no valid updatedAt")
    version = timestamp(value)
    if not math.isfinite(version) or version <= 0:
        raise ValueError("Chat response has no valid updatedAt")
    return version


def iso(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def truncated(value) -> bool:
    if isinstance(value, dict):
        return value.get("truncated") is True or any(truncated(v) for v in value.values())
    if isinstance(value, list):
        return any(truncated(v) for v in value)
    return False


def body_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        parts = content.get("parts")
        if parts is None:
            return content.get("text") or "```json\n" + json_text(content).rstrip() + "\n```"
    elif isinstance(content, list):
        parts = content
    else:
        return ""
    output = []
    for part in parts:
        if isinstance(part, str):
            output.append(part)
        elif isinstance(part, dict) and part.get("type") == "text":
            output.append(part.get("text", ""))
        else:
            output.append("```json\n" + json_text(part).rstrip() + "\n```")
    return "\n\n".join(output)


def markdown(record: dict, document: dict) -> str:
    title = record.get("title") or record["id"]
    text = "---\n" + "title: " + json.dumps(title, ensure_ascii=False) + "\n"
    text += f"chat_id: {record['id']}\nupdated: {iso(record['updated_at'])}\n"
    text += f"archived: {str(bool(record.get('archived'))).lower()}\n---\n\n# {title}\n\n"
    text += f"[Открыть в ChatGPT](https://chatgpt.com/c/{record['id']})\n\n"
    if document["format"] != "read_thread":
        raise ValueError("Unsupported backup format")
    messages = []
    for turn in document["data"]["turns"]:
        for item in turn.get("items", []):
            role = {"userMessage": "user", "agentMessage": "assistant"}.get(item["type"], item["type"])
            messages.append((role, item.get("text") or body_text(item.get("content", []))))
    labels = {"user": "Пользователь", "assistant": "ChatGPT", "system": "Система", "tool": "Инструмент"}
    for role, body in messages:
        if body.strip():
            text += f"---\n\n## {labels.get(role, role)}\n\n{body}\n\n"
    return text


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.private = root / ".backup"
        self.private.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_path = self.private / "state.json"
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text())
            if self.state.get("version") != 1:
                raise ValueError("Unsupported state version")
        else:
            self.state = {"version": 1, "chats": {}, "catalog": {}, "failures": {}}

    def checkpoint(self):
        atomic_write(self.state_path, json_text(self.state))

    def raw_path(self, chat_id: str) -> Path:
        return self.private / "chats" / (chat_id + ".json")

    def ready(self, record: dict) -> bool:
        previous = self.state["chats"].get(record["id"])
        if not previous or not self.raw_path(record["id"]).exists() or not (self.root / "chats" / (record["id"] + ".md")).exists():
            return False
        if "content_updated_at" not in previous:
            # One local read for legacy copies. Old manifests used catalog time,
            # which could overstate the version actually returned by read_thread.
            try:
                previous["content_updated_at"] = content_version(json.loads(self.raw_path(record["id"]).read_text()))
            except (OSError, ValueError, TypeError, KeyError):
                return False
        return previous["content_updated_at"] + VERSION_TOLERANCE >= record["updated_at"]

    def save(self, record: dict, document: dict):
        # Validate/render before replacing either file. Manifest is committed last.
        version = content_version(document)
        if version + VERSION_TOLERANCE < record["updated_at"]:
            raise ValueError("Chat response is older than the catalog; previous copy retained")
        record = {**record, "updated_at": version, "content_updated_at": version}
        rendered = markdown(record, document)
        raw = json_text(document)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        snapshot = self.private / "versions" / record["id"] / (digest + ".json")
        if not snapshot.exists():
            atomic_write(snapshot, raw)
        atomic_write(self.raw_path(record["id"]), raw)
        atomic_write(self.root / "chats" / (record["id"] + ".md"), rendered)
        self.state["chats"][record["id"]] = {**record, "sha256": digest}
        self.state["failures"].pop(record["id"], None)
        self.checkpoint()
        return self.state["chats"][record["id"]]

    def refresh_metadata(self, record: dict):
        previous = self.state["chats"][record["id"]]
        if (any(previous.get(k) != record.get(k) for k in ("title", "archived", "project_id"))
                or previous["updated_at"] != previous["content_updated_at"]):
            document = json.loads(self.raw_path(record["id"]).read_text())
            # Preserve the actual backed-up content version if a stale catalog is read.
            self.save({**record, "updated_at": previous["content_updated_at"]}, document)

    def index(self):
        records = sorted(self.state["chats"].values(), key=lambda r: r["updated_at"], reverse=True)
        text = f"# Web-чаты ChatGPT\n\nСохранено чатов: {len(records)}.\n\n"
        text += "Полнота и время последней проверки: [BACKUP-STATUS.md](BACKUP-STATUS.md).\n\n"
        for row in records:
            label = (row.get("title") or row["id"]).replace("[", "(").replace("]", ")").replace("\n", " ")
            text += f"- [{label}](chats/{row['id']}.md) — {iso(row['updated_at'])[:10]}\n"
        atomic_write(self.root / "INDEX.md", text)
