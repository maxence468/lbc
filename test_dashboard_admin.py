import http.client
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import dashboard


class DashboardAdminTest(unittest.TestCase):
    def test_command_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "key"
            key.write_text("test-only")
            with dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    with patch.dict(os.environ, VEILLE_ADMIN_KEY=str(key)), patch.object(dashboard, "admin_command", return_value=(200, "OK")) as execute:
                        for action, secret, status in [("stop-site", "", 403), ("work-update", "test-only", 404),
                                                       ("once", "test-only", 404), ("restart-bot", "test-only", 200)]:
                            conn = http.client.HTTPConnection(*server.server_address, timeout=5)
                            conn.request("POST", "/commande/" + action, headers={"X-Veille-Action": "1", "X-Veille-Key": secret})
                            self.assertEqual(conn.getresponse().status, status)
                            conn.close()
                        execute.assert_called_once_with("restart-bot", b"")
                finally:
                    server.shutdown()

    def test_scan_dispatch(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(dashboard, "ROOT", Path(folder)), patch.dict(
                os.environ, VEILLE_ADMIN_HELPER="/helper", VEILLE_UNIT="test.service"):
            with patch.object(dashboard.subprocess, "run", return_value=Mock(returncode=0)) as run:
                self.assertEqual(dashboard.admin_command("scan", b"")[0], 200)
                self.assertTrue((Path(folder) / ".veille.scan").exists())
                run.assert_called_once()
            with patch.object(dashboard.subprocess, "run", side_effect=[Mock(returncode=3), Mock(returncode=0, stdout="", stderr="")]) as run:
                self.assertEqual(dashboard.admin_command("scan", b"")[0], 202)
                self.assertEqual(run.call_args.args[0][-1], "once")
