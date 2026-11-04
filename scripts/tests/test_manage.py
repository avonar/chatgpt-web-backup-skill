import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

SPEC = importlib.util.spec_from_file_location("backup_skill_manage", Path(__file__).resolve().parents[1] / "manage.py")
manage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manage)


class HermesControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.private = Path(self.temp.name) / ".backup"
        self.config = {"output": self.temp.name, "proxy": "http://192.168.3.3:8888"}

    def heartbeat(self, when):
        self.private.mkdir(exist_ok=True)
        (self.private / "service.json").write_text(json.dumps({
            "pid": os.getpid(), "heartbeat_at": when, "alive": True}))

    def test_status_does_not_create_archive(self):
        self.assertEqual(manage.status(self.config)["saved_chats"], 0)
        self.assertFalse(self.private.exists())

    def test_stale_alive_flag_is_not_a_running_worker(self):
        self.heartbeat(time.time() - 3600)
        self.assertFalse(manage.worker_status(self.private)["running"])

    def test_future_heartbeat_is_not_a_running_worker(self):
        self.heartbeat(time.time() + 3600)
        self.assertFalse(manage.worker_status(self.private)["running"])

    def test_request_without_worker_is_not_silently_queued(self):
        result, code = manage.request(self.config)
        self.assertEqual(code, 3)
        self.assertFalse(result["queued"])
        self.assertFalse(self.private.exists())

    def test_explicit_offline_request_preserves_retry_options(self):
        result, code = manage.request(self.config, queue_offline=True, retry_failed=True, limit=2)
        self.assertEqual(code, 0)
        self.assertEqual(result["state"], "waiting_for_codex_worker")
        self.assertFalse(result["export_completed"])
        queued = json.loads((self.private / "pending.json").read_text())
        self.assertTrue(queued["retry_failed"])
        self.assertEqual(queued["limit"], 2)

    def test_active_worker_request_still_does_not_claim_export(self):
        self.heartbeat(time.time())
        result, code = manage.request(self.config)
        self.assertEqual(code, 0)
        self.assertTrue(result["queued"])
        self.assertFalse(result["export_completed"])
        self.assertFalse(result["worker"]["bridge_authorization_verified"])

    def test_links_use_remote_ids_and_encoded_account_host(self):
        links = manage.failure_links({"host_id": "chatgpt:account:user", "failures": {
            "remote-id": {"kind": "truncated"}}, "catalog": {"remote-id": {"title": "Chat"}}})
        self.assertEqual(links[0]["url"], "codex://threads/remote-id?hostId=chatgpt%3Aaccount%3Auser")

    def test_missing_account_host_does_not_generate_ambiguous_links(self):
        with self.assertRaises(ValueError):
            manage.failure_links({"failures": {"remote-id": {"kind": "fetch_error"}}})


if __name__ == "__main__":
    unittest.main()
