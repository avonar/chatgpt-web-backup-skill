"""Exercise the actual uv launcher and inherited IPC in temporary projects."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest

SKILL = Path(__file__).resolve().parents[2]
UV = shutil.which("uv")
SIGNED_NODE = Path("/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node")
NODE = str(SIGNED_NODE) if SIGNED_NODE.is_file() else shutil.which("node")


@unittest.skipUnless(UV, "uv is required for launcher integration tests")
class UVRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chatgpt-skill-uv-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cwd = self.root / "unrelated-project"
        self.cwd.mkdir()
        (self.cwd / "pyproject.toml").write_text('[project]\nname="unrelated"\nversion="0.0.0"\nrequires-python="<3.10"\n')
        (self.cwd / ".python-version").write_text("3.9\n")
        self.env = dict(os.environ)
        for key in ("CODEX_BACKUP_PYTHON", "UV_PYTHON", "UV_PROJECT_ENVIRONMENT", "PYTHONHOME", "PYTHONPATH"):
            self.env.pop(key, None)
        self.env.update({"UV_OFFLINE": "1", "UV_CACHE_DIR": str(self.root / "uv-cache"),
                         "VIRTUAL_ENV": str(self.root / "nonexistent-venv"),
                         "PYTHONDONTWRITEBYTECODE": "1", "UV_PYTHON_PREFERENCE": "only-managed"})
        probe = subprocess.run([UV, "python", "find", "--offline", "--no-project", ">=3.13,<3.14"],
                               cwd=self.cwd, env=self.env, text=True, capture_output=True, timeout=20)
        if probe.returncode:
            self.skipTest("Offline integration requires an already installed uv-managed Python 3.13")

    def test_helper_ignores_cwd_python_pin_and_active_virtualenv(self):
        config = self.root / "config.toml"
        config.write_text('output = ' + json.dumps(str(self.root / "archive")) +
                          '\nproxy = "http://192.168.3.3:8888"\n')
        result = subprocess.run([UV, "run", "--no-project", "--script", str(SKILL / "scripts/manage.py"),
                                 "--config", str(config), "status"], cwd=self.cwd,
                                env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["saved_chats"], 0)
        self.assertFalse((self.root / "archive").exists())
        self.assertFalse((self.cwd / ".venv").exists())

    @unittest.skipUnless(NODE, "Node is required for the parent/IPC integration test")
    def test_uv_preserves_ipc_and_node_owns_server_without_homebrew_python(self):
        project = self.root / "exporter"
        (project / "scripts").mkdir(parents=True)
        shutil.copyfile(SKILL / "assets/exporter/scripts/runner.mjs", project / "scripts/runner.mjs")
        fake_server = project / "fake-server.mjs"
        fake_server.write_text(textwrap.dedent('''\
            import { createInterface } from 'node:readline';
            createInterface({input: process.stdin}).on('line', line => {
              const req = JSON.parse(line);
              process.stdout.write(JSON.stringify({id:req.id,result:{server_parent:process.ppid}})+'\\n');
            });
        '''))
        fake_python = textwrap.dedent('''\
            # /// script
            # requires-python = ">=3.13,<3.14"
            # dependencies = []
            # ///
            import json, os, sys
            request = os.fdopen(int(os.environ['CODEX_BACKUP_REQUEST_FD']), 'w', buffering=1)
            response = os.fdopen(int(os.environ['CODEX_BACKUP_RESPONSE_FD']), 'r')
            def call(value):
                request.write(json.dumps(value)+'\\n')
                return json.loads(response.readline())
            assert call({'id':1,'method':'__bridge_open','params':{'server':SERVER,'env':{}}})['result']['opened']
            result = call({'id':2,'method':'probe'})['result']
            assert call({'id':3,'method':'__bridge_close'})['result'] == {}
            print(json.dumps({**result,'python_minor':sys.version_info.minor,'executable':sys.executable,
                              'isolated':sys.prefix != sys.base_prefix}))
        ''').replace("SERVER", repr(str(fake_server)))
        (project / "backup.py").write_text(fake_python)
        self.env.update({"CODEX_BACKUP_UV": UV, "PATH": "/usr/bin:/bin"})
        proc = subprocess.Popen([NODE, str(project / "scripts/runner.mjs"), "doctor"],
                                cwd=self.cwd, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            self.fail("uv runtime or inherited IPC did not finish")
        self.assertEqual(proc.returncode, 0, err)
        result = json.loads(out)
        self.assertEqual(result["python_minor"], 13)
        self.assertTrue(result["isolated"])
        self.assertEqual(result["server_parent"], proc.pid)
        self.assertNotIn("/opt/homebrew/", result["executable"])


if __name__ == "__main__":
    unittest.main()
