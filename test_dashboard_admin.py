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
        with dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with patch.object(dashboard, "admin_command", return_value=(200, "OK")) as execute:
                    for action, header, status in [("stop-site", "", 403), ("work-update", "1", 404),
                                                   ("once", "1", 404), ("restart-bot", "1", 200)]:
                        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
                        conn.request("POST", "/commande/" + action, headers={"X-Veille-Action": header})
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
