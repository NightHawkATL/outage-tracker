import csv
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class HistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.previous_cwd = os.getcwd()
        os.chdir(cls.temp.name)
        real_open = open
        real_exists = os.path.exists
        real_makedirs = os.makedirs

        def local_path(path):
            path = os.fspath(path)
            if path == "/app/auth_key":
                return os.path.join(cls.temp.name, "auth_key")
            if path == "/app/auth_key/secret.key":
                return os.path.join(cls.temp.name, "auth_key", "secret.key")
            return path

        spec = importlib.util.spec_from_file_location("outage_app", ROOT / "app.py")
        cls.module = importlib.util.module_from_spec(spec)
        with patch("builtins.open", side_effect=lambda path, *args, **kwargs: real_open(local_path(path), *args, **kwargs)), \
             patch("os.path.exists", side_effect=lambda path: real_exists(local_path(path))), \
             patch("os.makedirs", side_effect=lambda path, *args, **kwargs: real_makedirs(local_path(path), *args, **kwargs)), \
             patch("subprocess.run"), patch.dict(os.environ):
            spec.loader.exec_module(cls.module)
        cls.module.app.template_folder = str(ROOT / "templates")
        cls.module.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.previous_cwd)
        cls.temp.cleanup()
        time.tzset()

    def setUp(self):
        self.module.HISTORY_FILE = os.path.join(self.temp.name, "history.json")
        self.module.HISTORY_BACKUP_FILE = os.path.join(self.temp.name, "history_backup.json")
        if os.path.exists(self.module.HISTORY_BACKUP_FILE):
            os.remove(self.module.HISTORY_BACKUP_FILE)
        self.history = {
            "grid": [
                {"company": "Utility", "zip": "00123", "start": "2026-12-01 09:00 AM",
                 "end": "2026-12-01 09:30 AM", "duration_mins": 30, "max_affected": 5},
                {"time": "2026-12-03 10:11:12 AM", "status": "HOME MAINS RESTORED"},
            ],
            "ups": [],
            "watchdog": [{"target": "=unsafe", "start": "2026-12-02 10:00 AM",
                          "end": "2026-12-02 10:10 AM", "duration_mins": 10}],
            "snmp": [],
            "mqtt_errors": [{"time": "2026-12-04 01:02:03 PM", "error": "+failure"}],
            "tailscale_errors": [{"time": "2026-12-02 01:02:03 PM", "error": "connection failed"}],
            "other_history": [{"extra": "preserved"}],
        }
        with open(self.module.HISTORY_FILE, "w") as file:
            json.dump(self.history, file)
        self.client = self.module.app.test_client()
        with self.client.session_transaction() as session:
            session["logged_in"] = True
            session["login_time"] = time.time()

    def test_view_combines_categories_and_sorts_mixed_timestamps(self):
        response = self.client.get("/history")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("MQTT errors", html)
        self.assertIn("Tailscale errors", html)
        self.assertIn("2026-12-01 09:00:00 AM", html)
        self.assertLess(html.index("+failure"), html.index("HOME MAINS RESTORED"))
        self.assertLess(html.index("HOME MAINS RESTORED"), html.index("=unsafe"))
        filtered = self.client.get("/history?category=grid&from_date=2026-12-03")
        self.assertIn("HOME MAINS RESTORED", filtered.get_data(as_text=True))
        self.assertNotIn("Utility", filtered.get_data(as_text=True))
        searched = self.client.get("/history?search=connection")
        self.assertIn("connection failed", searched.get_data(as_text=True))
        self.assertNotIn("HOME MAINS RESTORED", searched.get_data(as_text=True))
        self.assertEqual(self.client.get("/history?from_date=bad").status_code, 400)

    def test_csv_filters_normalizes_timestamps_and_neutralizes_formulas(self):
        response = self.client.get("/history/export.csv?category=watchdog")
        self.assertEqual(response.status_code, 200)
        rows = list(csv.DictReader(io.StringIO(response.get_data(as_text=True).lstrip("\ufeff"))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Network target"], "'=unsafe")
        self.assertEqual(rows[0]["Start"], "2026-12-02 10:00:00 AM")
        response = self.client.get("/history/export.csv?category=mqtt_errors")
        rows = list(csv.DictReader(io.StringIO(response.get_data(as_text=True).lstrip("\ufeff"))))
        self.assertEqual(rows[0]["Error"], "'+failure")

    def test_backup_is_complete_and_exports_require_login(self):
        response = self.client.get("/history/backup.json")
        self.assertEqual(response.get_json(), self.history)
        anonymous = self.module.app.test_client()
        for path in ("/history", "/history/export.csv", "/history/backup.json"):
            self.assertEqual(anonymous.get(path).status_code, 302)

    def test_clear_date_handles_mains_and_error_timestamps_and_undo(self):
        response = self.client.post("/history/clear", data={
            "category": "all", "mode": "date", "clear_date": "2026-12-03",
        })
        self.assertEqual(response.status_code, 302)
        history = self.module.load_history()
        self.assertEqual(history["grid"], self.history["grid"][1:])
        self.assertEqual(history["mqtt_errors"], self.history["mqtt_errors"])
        self.assertEqual(history["tailscale_errors"], [])
        self.assertEqual(history["other_history"], self.history["other_history"])
        self.client.post("/history/undo")
        self.assertEqual(self.module.load_history(), self.history)

    def test_clear_one_error_category_and_keep_count(self):
        self.history["mqtt_errors"].append({"time": "2026-12-05 01:02:03 PM", "error": "new error"})
        with open(self.module.HISTORY_FILE, "w") as file:
            json.dump(self.history, file)
        response = self.client.post("/history/clear", data={
            "category": "mqtt_errors", "mode": "count", "clear_count": "1",
        })
        self.assertEqual(response.status_code, 302)
        history = self.module.load_history()
        self.assertEqual(history["mqtt_errors"], self.history["mqtt_errors"][-1:])
        self.assertEqual(history["tailscale_errors"], self.history["tailscale_errors"])

    def test_invalid_clear_never_removes_history(self):
        for data in (
            {"category": "all", "mode": "count", "clear_count": ""},
            {"category": "all", "mode": "count", "clear_count": "0"},
            {"category": "all", "mode": "date", "clear_date": "invalid"},
            {"category": "unexpected", "mode": "all"},
            {},
        ):
            self.assertEqual(self.client.post("/history/clear", data=data).status_code, 400)
            self.assertEqual(self.module.load_history(), self.history)
            self.assertFalse(os.path.exists(self.module.HISTORY_BACKUP_FILE))


if __name__ == "__main__":
    unittest.main()
