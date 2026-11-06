"""Use the installed MCP server with the app's signed Node, not a private auth token."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import select
import time


class BridgeError(RuntimeError):
    pass


class ToolError(BridgeError):
    """An individual chat failed, while the bridge itself is still connected."""


def unpack(result: dict) -> dict:
    if result.get("isError"):
        # Tool error text can contain private chat text; don't echo it to cron logs.
        message = " ".join(x.get("text", "") for x in result.get("content", []) if x.get("type") == "text").lower()
        if re.search(r"(?:http[ _:=]*(?:401|403|429)\b|status(?: code)?[ _:=]+(?:401|403|429)\b|\brate[ -]limit|unauthoriz|not authenticated|proxy|network|timeout|fetch failed)", message):
            raise BridgeError("Desktop tool reported a network, authentication, or rate-limit failure")
        raise ToolError("Desktop tool could not read this chat")
    for block in result.get("content", []):
        if block.get("type") != "text":
            continue
        try:
            value = json.loads(block["text"])
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            return value
    raise BridgeError("Desktop tool did not return JSON")


def installed_server(root: Path) -> Path:
    paths = list(root.glob("*/server.mjs"))
    if not paths:
        raise BridgeError("codex-app-tools is not installed")
    return max(paths, key=lambda p: p.stat().st_mtime)


def socket_candidates() -> list[Path]:
    paths = []
    if os.environ.get("CODEX_APP_TOOLS_PIPE_PATH"):
        paths.append(Path(os.environ["CODEX_APP_TOOLS_PIPE_PATH"]))
    directory = Path("/tmp/codex-app-tools")
    if directory.exists():
        paths += sorted(directory.glob("*.sock"), key=lambda p: p.stat().st_mtime, reverse=True)
    return list(dict.fromkeys(p for p in paths if p.exists() and p.is_socket()))


class MCP:
    def __init__(self, config: dict, pipe: Path):
        if not os.environ.get("CODEX_BACKUP_REQUEST_FD"):
            raise BridgeError("Use the signed runtime: node scripts/runner.mjs (see README)")
        env = {"CODEX_APP_TOOLS_PIPE_PATH": str(pipe),
                    "HTTP_PROXY": config["proxy"], "HTTPS_PROXY": config["proxy"],
                    "http_proxy": config["proxy"], "https_proxy": config["proxy"],
                    "NO_PROXY": "localhost,127.0.0.1,::1", "no_proxy": "localhost,127.0.0.1,::1"}
        self.writer = os.fdopen(os.dup(int(os.environ["CODEX_BACKUP_REQUEST_FD"])), "w", encoding="utf-8", buffering=1)
        self.response_fd = os.dup(int(os.environ["CODEX_BACKUP_RESPONSE_FD"]))
        self.buffer = b""
        self.timeout = config.get("request_timeout_seconds", 90)
        self.next_id = 0
        self.caller = config["caller_thread_id"]
        self.calls = 0
        self.request("__bridge_open", {"server": str(installed_server(Path(config["plugin_root"]))), "env": env})

    def notify(self, method: str, params: dict | None = None):
        self.writer.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n")
        self.writer.flush()

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        request_id = self.next_id
        self.writer.write(json.dumps({"jsonrpc": "2.0", "id": request_id,
                                            "method": method, "params": params or {}}) + "\n")
        self.writer.flush()
        deadline = time.monotonic() + self.timeout
        while True:
            # Keep our own buffer: TextIO buffering plus select can miss already-read lines.
            while b"\n" not in self.buffer:
                if not select.select([self.response_fd], [], [], max(0.001, deadline - time.monotonic()))[0]:
                    raise BridgeError("Desktop MCP request timed out")
                chunk = os.read(self.response_fd, 65536)
                if not chunk:
                    raise BridgeError("Desktop MCP connection closed")
                self.buffer += chunk
            line, self.buffer = self.buffer.split(b"\n", 1)
            response = json.loads(line)
            if response.get("error") and response.get("id") is None:
                raise BridgeError("Desktop MCP process failed")
            if response.get("id") != request_id:
                if time.monotonic() >= deadline:
                    raise BridgeError("Desktop MCP request timed out")
                continue
            if "error" in response:
                message = response['error'].get('message', '') if method in ('initialize', 'tools/list') else ''
                raise BridgeError(f"Desktop MCP RPC error {response['error'].get('code')}: {message}")
            return response["result"]

    def initialize(self):
        self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                    "clientInfo": {"name": "codex-web-backup", "version": "0.1.0"}})
        self.notify("notifications/initialized")
        tools = self.request("tools/list")["tools"]
        names = {tool["name"] for tool in tools}
        if not {"read_thread", "list_archived_threads"} <= names:
            raise BridgeError("Required desktop tools are unavailable")

    def tool(self, name: str, arguments: dict) -> dict:
        self.calls += 1
        return unpack(self.request("tools/call", {"name": name, "arguments": arguments,
                       "_meta": {"openai/threadId": self.caller}}))

    def close(self):
        try:
            self.request("__bridge_close")
        finally:
            self.writer.close()
            os.close(self.response_fd)


def connect(config: dict) -> MCP:
    candidates = socket_candidates()
    for pipe in candidates:
        client = None
        try:
            client = MCP(config, pipe)
            client.initialize()
            return client
        except (BridgeError, OSError):
            if client is not None:
                try:
                    client.close()
                except (BridgeError, OSError):
                    pass  # Cleanup failure must not hide the next working socket.
    raise BridgeError("No usable desktop bridge. Open ChatGPT/Codex and sign in; the app must stay running")
