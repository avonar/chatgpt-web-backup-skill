import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from codex_web_backup.service import consume_request, enqueue


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {"output": self.temp.name}
        self.private = Path(self.temp.name) / ".backup"

    def request(self):
        return json.loads((self.private / "pending.json").read_text())

    def test_enqueue_coalesces_requests_without_network_or_desktop(self):
        enqueue(self.config)
        first = self.request()
        enqueue(self.config)
        self.assertNotEqual(first["nonce"], self.request()["nonce"])
        self.assertEqual(len(list(self.private.glob("pending*.json"))), 1)

    def test_newer_request_is_not_deleted_by_finishing_old_run(self):
        enqueue(self.config)
        first = self.request()
        enqueue(self.config)
        second = self.request()
        consume_request(self.private, first["nonce"], {}, now=100)
        self.assertEqual(self.request(), second)

    def test_failure_retains_request_with_backoff(self):
        enqueue(self.config)
        current = self.request()
        consume_request(self.private, current["nonce"], {"error": "offline"}, now=100)
        self.assertEqual(self.request()["retry_after"], 3700)

    def test_success_removes_only_consumed_request(self):
        enqueue(self.config)
        consume_request(self.private, self.request()["nonce"], {"downloaded": 0}, now=100)
        self.assertFalse((self.private / "pending.json").exists())


if __name__ == "__main__":
    unittest.main()
