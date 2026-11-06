from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from codex_web_backup import mcp


class ConnectionTests(unittest.TestCase):
    def test_cleanup_error_does_not_block_next_socket(self):
        stale = Mock()
        stale.initialize.side_effect = mcp.BridgeError("stale socket")
        stale.close.side_effect = mcp.BridgeError("closed connection")
        working = Mock()
        with patch.object(mcp, "socket_candidates", return_value=[Path("stale"), Path("working")]), \
             patch.object(mcp, "MCP", side_effect=[stale, working]) as constructor:
            self.assertIs(mcp.connect({}), working)
        self.assertEqual(constructor.call_count, 2)
        working.close.assert_not_called()

    def test_constructor_failure_does_not_block_next_socket(self):
        working = Mock()
        with patch.object(mcp, "socket_candidates", return_value=[Path("stale"), Path("working")]), \
             patch.object(mcp, "MCP", side_effect=[OSError("gone socket"), working]):
            self.assertIs(mcp.connect({}), working)

    def test_all_failed_sockets_report_a_transport_error(self):
        stale = Mock()
        stale.initialize.side_effect = mcp.BridgeError("stale")
        stale.close.side_effect = OSError("gone")
        with patch.object(mcp, "socket_candidates", return_value=[Path("stale")]), \
             patch.object(mcp, "MCP", return_value=stale):
            with self.assertRaisesRegex(mcp.BridgeError, "No usable desktop bridge"):
                mcp.connect({})


if __name__ == "__main__":
    unittest.main()
