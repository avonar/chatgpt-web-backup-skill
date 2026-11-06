from copy import deepcopy
import fcntl
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from codex_web_backup.backup import local_catalog, read_chat, run, verify_proxy
from codex_web_backup.mcp import BridgeError, ToolError
from codex_web_backup.storage import Store


def record(chat="chat-a", updated=100):
    return {"id": chat, "title": "Title " + chat, "updated_at": updated,
            "archived": False, "project_id": None, "source": "desktop_catalog"}


def page(chat="chat-a", turn="turn-a", text="whole answer", cursor=None, cut=False, updated=100):
    item = {"type": "agentMessage", "id": "message-" + turn, "text": text}
    if cut:
        item["truncated"] = True
    return {"thread": {"id": chat, "title": chat, "updatedAt": updated},
            "turns": [{"id": turn, "items": [item]}],
            "page": {"order": "newest_first", "hasMore": cursor is not None, "nextCursor": cursor},
            "attachments": []}


class FakeClient:
    def __init__(self, pages=None, archives=None, updated=100):
        self.calls = 0
        self.requests = []
        self.pages = pages or {}
        self.archives = archives
        self.closed = False
        self.updated = updated

    def tool(self, name, arguments):
        self.calls += 1
        self.requests.append((name, arguments))
        if name == "list_archived_threads":
            return deepcopy(self.archives or {"threads": [], "nextCursor": None})
        result = self.pages.get((arguments["threadId"], arguments.get("cursor")),
                                page(arguments["threadId"], updated=self.updated))
        if isinstance(result, Exception):
            raise result
        return deepcopy(result)

    def close(self):
        self.closed = True


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = {"output": str(self.root), "request_delay_seconds": 0,
                       "archive_check_seconds": 3600, "codex_config": str(self.root / "config.toml"),
                       "proxy": "http://192.168.3.3:8888"}
        (self.root / "config.toml").write_text('[network]\nproxy_url="http://192.168.3.3:8888"\n')
        self.records = [record()]
        self.client = FakeClient()
        self.factory_calls = 0

    def factory(self, config):
        self.factory_calls += 1
        return self.client

    def execute(self, **kwargs):
        with patch("codex_web_backup.backup.local_catalog", return_value=(self.records,
                   {"host_id": "account", "initial_build_complete": True})):
            return run(self.config, client_factory=self.factory, **kwargs)

    def test_unchanged_second_run_never_opens_bridge_or_rewrites_chat(self):
        first = self.execute()
        self.assertEqual(first["downloaded"], 1)
        path = self.root / "chats/chat-a.md"
        modified = path.stat().st_mtime_ns
        second = self.execute()
        self.assertEqual(second["downloaded"], 0)
        self.assertEqual(second["tool_calls"], 0)
        self.assertEqual(self.factory_calls, 1)
        self.assertEqual(path.stat().st_mtime_ns, modified)

    def test_only_changed_chat_is_fetched(self):
        self.records = [record(), record("chat-b")]
        self.execute()
        self.client = FakeClient(updated=200)
        self.records[1]["updated_at"] = 200
        result = self.execute()
        reads = [args["threadId"] for name, args in self.client.requests if name == "read_thread"]
        self.assertEqual(reads, ["chat-b"])
        self.assertEqual(result["downloaded"], 1)

    def test_dry_run_makes_no_calls_and_does_not_commit_state(self):
        result = self.execute(dry_run=True)
        self.assertEqual(result["network_requests"], 0)
        self.assertEqual(self.factory_calls, 0)
        self.assertFalse((self.root / ".backup/state.json").exists())

    def test_pagination_is_chronological_and_preserves_long_text_below_cap(self):
        long_text = "x" * 19000
        self.client = FakeClient({("chat-a", None): page(turn="new", text=long_text, cursor="older"),
                                  ("chat-a", "older"): page(turn="old", text="earlier")})
        self.execute()
        text = (self.root / "chats/chat-a.md").read_text()
        self.assertLess(text.index("earlier"), text.index(long_text))
        self.assertIn(long_text, text)

    def test_truncation_keeps_previous_complete_copy_and_is_not_refetched(self):
        self.execute()
        path = self.root / "chats/chat-a.md"
        original = path.read_text()
        self.records[0]["updated_at"] = 200
        self.client = FakeClient({("chat-a", None): page(text="cut answer", cut=True)})
        result = self.execute()
        self.assertEqual(result["incomplete_chats"], 1)
        self.assertEqual(path.read_text(), original)
        self.assertTrue((self.root / ".backup/incomplete/chat-a.json").exists())
        calls = self.factory_calls
        self.execute()
        self.assertEqual(self.factory_calls, calls)
        self.assertEqual(Store(self.root).state["chats"]["chat-a"]["updated_at"], 100)

    def test_failed_pagination_preserves_good_copy_and_never_advances_version(self):
        self.execute()
        original = (self.root / "chats/chat-a.md").read_text()
        self.records[0]["updated_at"] = 200
        self.client = FakeClient({("chat-a", None): page(cursor="same"),
                                  ("chat-a", "same"): page(cursor="same")})
        result = self.execute()
        self.assertIn("error", result)
        self.assertEqual((self.root / "chats/chat-a.md").read_text(), original)
        self.assertEqual(Store(self.root).state["chats"]["chat-a"]["updated_at"], 100)

    def test_archive_refresh_is_batched_without_reading_unchanged_bodies(self):
        self.execute()
        self.client = FakeClient(archives={"threads": [{"id": "chat-a", "kind": "chatgpt",
                    "title": "Archived title", "updatedAt": 100}], "nextCursor": None})
        result = self.execute(force_archives=True)
        self.assertEqual(result["tool_calls"], 1)
        self.assertTrue(Store(self.root).state["chats"]["chat-a"]["archived"])
        self.assertIn("Archived title", (self.root / "chats/chat-a.md").read_text())

    def test_account_switch_is_rejected(self):
        self.execute()
        with patch("codex_web_backup.backup.local_catalog", return_value=(self.records, {"host_id": "other"})):
            result = run(self.config, client_factory=self.factory)
        self.assertIn("Account changed", result["error"])

    def test_mismatched_proxy_stops_before_network(self):
        self.config["proxy"] = "http://other:8888"
        result = self.execute()
        self.assertIn("proxy", result["error"])
        self.assertEqual(self.factory_calls, 0)

    def test_parallel_run_is_skipped(self):
        store = Store(self.root)
        with (store.private / "run.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.execute()
        self.assertIn("skipped", result)
        self.assertEqual(self.factory_calls, 0)

    def test_version_history_retains_previous_raw_json(self):
        self.execute()
        self.records[0]["updated_at"] = 200
        self.client = FakeClient({("chat-a", None): page(text="updated text", updated=200)})
        self.execute()
        versions = list((self.root / ".backup/versions/chat-a").glob("*.json"))
        self.assertEqual(len(versions), 2)
        self.assertTrue(any("whole answer" in p.read_text() for p in versions))

    def test_conflicting_duplicate_turns_are_rejected(self):
        client = FakeClient({("chat-a", None): page(turn="same", text="new", cursor="older"),
                             ("chat-a", "older"): page(turn="same", text="different")})
        with self.assertRaises(BridgeError):
            read_chat(client, record(), self.config)

    def test_old_ids_from_app_bindings_are_fetched_once_without_date_probe(self):
        self.records = []
        global_path = self.root / "global.json"
        global_path.write_text(json.dumps({"electron-persisted-atom-state": {
            "client-thread-bindings-v1": {"local-chatgpt:local-id": "old-chat"}}}))
        self.config["global_state"] = str(global_path)
        old_page = page(chat="old-chat")
        old_page["thread"].update(title="Resolved old title", updatedAt=50)
        self.client = FakeClient({("old-chat", None): old_page})
        self.execute()
        self.assertEqual(Store(self.root).state["chats"]["old-chat"]["updated_at"], 50)
        self.assertIn("Resolved old title", (self.root / "chats/old-chat.md").read_text())
        self.assertEqual([name for name, _ in self.client.requests], ["list_archived_threads", "read_thread"])
        count = self.factory_calls
        self.execute()
        self.assertEqual(self.factory_calls, count)

    def test_one_unavailable_old_chat_does_not_block_other_chats(self):
        self.records = [record(), record("chat-b", updated=90)]
        self.client = FakeClient({("chat-a", None): ToolError("not found")})
        result = self.execute()
        self.assertEqual(result["downloaded"], 1)
        self.assertTrue((self.root / "chats/chat-b.md").exists())
        self.assertEqual(Store(self.root).state["failures"]["chat-a"]["kind"], "unavailable_chat")

    def test_stale_body_never_replaces_good_copy_or_advances_version(self):
        self.execute()
        original = (self.root / "chats/chat-a.md").read_bytes()
        self.records[0]["updated_at"] = 200
        self.client = FakeClient(updated=100)
        result = self.execute()
        self.assertIn("error", result)
        state = Store(self.root).state
        self.assertEqual(state["chats"]["chat-a"]["updated_at"], 100)
        self.assertEqual(state["failures"]["chat-a"]["updated_at"], 200)
        self.assertEqual((self.root / "chats/chat-a.md").read_bytes(), original)
        self.client = FakeClient(updated=200)
        result = self.execute(retry_failed=True)
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(Store(self.root).state["chats"]["chat-a"]["updated_at"], 200)

    def test_stale_initial_body_is_not_reported_as_saved(self):
        self.records[0]["updated_at"] = 200
        result = self.execute()
        self.assertEqual(result["downloaded"], 0)
        self.assertEqual(result["saved_chats"], 0)
        self.assertFalse((self.root / "chats/chat-a.md").exists())

    def test_newer_response_version_is_saved_and_does_not_refetch(self):
        self.client = FakeClient(updated=200)
        self.execute()
        self.assertEqual(Store(self.root).state["chats"]["chat-a"]["updated_at"], 200)
        count = self.factory_calls
        self.execute()
        self.assertEqual(self.factory_calls, count)

    def test_missing_response_version_is_rejected(self):
        response = page()
        del response["thread"]["updatedAt"]
        self.client = FakeClient({("chat-a", None): response})
        result = self.execute()
        self.assertIn("error", result)
        self.assertEqual(result["saved_chats"], 0)

    def test_submillisecond_rounding_does_not_refetch(self):
        self.records[0]["updated_at"] = 100.0005
        self.execute()
        self.assertEqual(Store(self.root).state["chats"]["chat-a"]["updated_at"], 100)
        count = self.factory_calls
        self.execute()
        self.assertEqual(self.factory_calls, count)

    def test_legacy_overstated_manifest_is_repaired_from_body_not_trusted(self):
        self.execute()
        store = Store(self.root)
        store.state["chats"]["chat-a"].pop("content_updated_at", None)
        store.state["chats"]["chat-a"]["updated_at"] = 200
        store.checkpoint()
        self.records[0]["updated_at"] = 200
        self.assertEqual(self.execute(dry_run=True)["to_download"], 1)
        self.client = FakeClient(updated=200)
        result = self.execute()
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(Store(self.root).state["chats"]["chat-a"]["content_updated_at"], 200)

    def test_valid_legacy_backup_is_verified_locally_without_refetch(self):
        self.execute()
        store = Store(self.root)
        store.state["chats"]["chat-a"].pop("content_updated_at", None)
        store.checkpoint()
        before = (self.root / "chats/chat-a.md").stat().st_mtime_ns
        result = self.execute()
        self.assertEqual(result["tool_calls"], 0)
        self.assertEqual((self.root / "chats/chat-a.md").stat().st_mtime_ns, before)
        self.assertEqual(Store(self.root).state["chats"]["chat-a"]["content_updated_at"], 100)

    def test_archive_metadata_survives_stale_equal_date_local_catalog(self):
        self.records[0]["updated_at"] = 100.0005  # Same source time rounded differently.
        self.execute()
        self.client = FakeClient(archives={"threads": [{"id": "chat-a", "kind": "chatgpt",
                    "title": "Archived title", "updatedAt": 100}], "nextCursor": None})
        self.execute(force_archives=True)
        self.client = FakeClient()
        result = self.execute()
        saved = Store(self.root).state["chats"]["chat-a"]
        self.assertTrue(saved["archived"])
        self.assertEqual(saved["title"], "Archived title")
        self.assertEqual(result["tool_calls"], 0)

    def test_invalid_response_versions_are_rejected_before_commit(self):
        for invalid in (False, float("nan"), float("inf"), -1, 0, {"timestamp": 100}):
            with self.subTest(updatedAt=invalid):
                response = page(updated=invalid)
                self.client = FakeClient({("chat-a", None): response})
                result = self.execute(retry_failed=True)
                self.assertIn("error", result)
                self.assertEqual(result["saved_chats"], 0)

    def test_same_source_title_change_with_same_version_is_applied_locally(self):
        self.execute()
        self.records[0]["title"] = "New local title"
        result = self.execute()
        self.assertEqual(result["tool_calls"], 0)
        self.assertIn("New local title", (self.root / "chats/chat-a.md").read_text())

    def test_fresh_archive_batch_allows_unarchive_without_new_body(self):
        self.execute()
        self.client = FakeClient(archives={"threads": [{"id": "chat-a", "kind": "chatgpt",
                    "title": "Archived title", "updatedAt": 100}], "nextCursor": None})
        self.execute(force_archives=True)
        self.client = FakeClient(archives={"threads": [], "nextCursor": None})
        result = self.execute(force_archives=True)
        saved = Store(self.root).state["chats"]["chat-a"]
        self.assertFalse(saved["archived"])
        self.assertEqual(saved["title"], self.records[0]["title"])
        self.assertEqual([name for name, _ in self.client.requests], ["list_archived_threads"])


if __name__ == "__main__":
    unittest.main()
