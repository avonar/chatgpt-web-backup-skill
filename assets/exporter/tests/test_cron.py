import contextlib
import io
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/install_cron.py"


class CronTests(unittest.TestCase):
    def invoke(self, existing):
        writes = []
        def fake_run(command, **kwargs):
            if command == ["/usr/bin/crontab", "-l"]:
                return subprocess.CompletedProcess(command, 0, existing, "")
            self.assertEqual(command, ["/usr/bin/crontab", "-"])
            writes.append(kwargs["input"])
            return subprocess.CompletedProcess(command, 0)
        with patch.object(sys, "argv", [str(SCRIPT)]), patch("subprocess.run", side_effect=fake_run), contextlib.redirect_stdout(io.StringIO()):
            runpy.run_path(str(SCRIPT), run_name="__main__")
        return writes

    def test_other_jobs_are_preserved_and_install_is_idempotent(self):
        unrelated = "# unrelated task\n3 4 * * * /usr/bin/true\n"
        writes = self.invoke(unrelated)
        self.assertEqual(len(writes), 1)
        self.assertTrue(writes[0].startswith(unrelated))
        self.assertIn("17 * * * * ", writes[0])
        self.assertIn("runner.mjs", writes[0])
        self.assertIn("backup.toml run --quiet", writes[0])
        self.assertEqual(self.invoke(writes[0]), [])

    def test_malformed_existing_block_is_not_replaced(self):
        with self.assertRaises(SystemExit):
            self.invoke("# BEGIN codex-web-backup\n0 * * * * something\n")


if __name__ == "__main__":
    unittest.main()
