import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "slate7_dashboard.py"


class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.env = patch.dict(os.environ, {
            "SLATE7_DATA_DIR": cls.temp.name,
            "SLATE7_ROUTER": "root@router.example",
            "SLATE7_MAGICDNS_HOST": "router.example.ts.net",
            "SLATE7_PORT": "8765",
        })
        cls.env.start()
        spec = importlib.util.spec_from_file_location("dashboard", SOURCE)
        cls.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.app)
        cls.app.init_db()

    @classmethod
    def tearDownClass(cls):
        cls.app.db.close()
        cls.env.stop()
        cls.temp.cleanup()

    def test_configuration(self):
        self.assertEqual(self.app.ROUTER, "root@router.example")
        self.assertIn("nslookup router.example.ts.net", self.app.SLOW_CMD)
        self.assertEqual(self.app.HOST, "127.0.0.1")

    def test_parse(self):
        self.assertEqual(self.app.parse("temp=50000\nfoo=a=b\ninvalid"), {"temp": "50000", "foo": "a=b"})

    def test_clients(self):
        clients = self.app.parse_clients({
            "lease_1": "aa:bb:cc:dd:ee:ff|192.0.2.2|test",
            "assoc_wlan0_1": "AA:BB:CC:DD:EE:FF|-60",
            "ssid_wlan0": "Test",
        })
        self.assertEqual(clients[0]["hostname"], "test")
        self.assertEqual(clients[0]["signal"], -60)

    def test_cpu_times(self):
        self.assertEqual(self.app.cpu_times("cpu 1 2 3 4 5"), (15, 9))

    def test_history(self):
        with self.app.db:
            self.app.db.execute("INSERT INTO samples(ts,temp) VALUES (?,?)", (time.time(), 42.5))
        self.assertEqual(self.app.history("30m")["history"][-1]["temp"], 42.5)

    def test_stale_snapshot(self):
        self.assertFalse(self.app.snapshot()["ok"])

    def test_ssh_arguments(self):
        with patch.object(self.app.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "temp=42"
            self.assertEqual(self.app.ssh("example"), {"temp": "42"})
            self.assertIn("BatchMode=yes", run.call_args.args[0])
            self.assertEqual(run.call_args.args[0][-2], "root@router.example")
