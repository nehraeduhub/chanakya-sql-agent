import os
import re
import unittest
from unittest import mock

from chanakya.netguard import check_host, check_url
from chanakya.web import create_app

from . import fake_llm
from .helpers import make_demo_db, tmpdir


class OfflineLock(unittest.TestCase):
    def test_addresses(self):
        for ok in ("127.0.0.1", "localhost", "10.20.30.40", "172.20.1.1", "192.168.1.5", "::1", "fd00::5"):
            self.assertTrue(check_host(ok)[0], ok)
        for bad in ("8.8.8.8", "1.1.1.1", "2606:4700::1111"):
            self.assertFalse(check_host(bad)[0], bad)
        self.assertTrue(check_url("http://127.0.0.1:11434")[0])
        self.assertFalse(check_url("https://8.8.8.8/v1")[0])

    def test_extra_internal_range(self):
        with mock.patch.dict(os.environ, {"CHANAKYA_ALLOW_NETWORKS": "100.64.0.0/10, 164.100.0.0/16"}):
            self.assertTrue(check_host("164.100.5.9")[0])
            self.assertTrue(check_host("100.70.1.1")[0])
            self.assertFalse(check_host("8.8.8.8")[0])


class RepairAndLock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tmpdir()
        cls.db_path = make_demo_db(cls.tmp.name)
        cls.srv, cls.url = fake_llm.start()
        cls.app = create_app(cls.tmp.name + "/data")
        cls.store = cls.app.extensions["chanakya_store"]
        cls.store.create_user("boss", "boss-pass-123", "admin")
        cls.store.create_user("clerk", "clerk-pass-123", "user")
        cls.store.save_model({"name": "Q", "provider": "ollama", "base_url": cls.url, "model": "m",
                              "api_key": "very-secret-api-key"})
        cls.store.save_database({"name": "Demo", "db_type": "sqlite", "database": cls.db_path,
                                 "profile_values": "1"})

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.tmp.cleanup()

    def login(self, user, pw):
        c = self.app.test_client()
        tok = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/login").get_data(as_text=True)).group(1)
        c.post("/login", data={"username": user, "password": pw, "csrf_token": tok})
        csrf = re.search(r'name="csrf-token" content="([^"]+)"', c.get("/").get_data(as_text=True)).group(1)
        return c, csrf

    def test_public_model_url_refused(self):
        c, csrf = self.login("boss", "boss-pass-123")
        r = c.post("/portal/models/new", data={"csrf_token": csrf, "name": "cloud", "provider": "openai",
                                               "base_url": "https://8.8.8.8/v1", "model": "x", "action": "save"},
                   follow_redirects=True)
        self.assertIn("Offline lock", r.get_data(as_text=True))
        self.assertEqual(len(self.store.list_models()), 1)
        j = c.post("/portal/models/test", data={"csrf_token": csrf, "provider": "openai",
                                                "base_url": "https://8.8.8.8/v1", "model": "x"}).get_json()
        self.assertFalse(j["ok"])
        self.assertIn("Offline lock", j["message"])

    def test_descriptive_answer(self):
        c, csrf = self.login("boss", "boss-pass-123")
        r = c.post("/api/ask", json={"question": "How many personnel in each unit?"}, headers={"X-CSRF-Token": csrf})
        import json
        ev = [json.loads(x) for x in r.get_data(as_text=True).splitlines() if x.strip()]
        answers = [e for e in ev if e["type"] == "answer"]
        self.assertEqual(len(answers), 1)
        self.assertIn("Signals Wing", answers[0]["text"])

    def test_repair_mode_pauses_users_not_admins(self):
        admin, acsrf = self.login("boss", "boss-pass-123")
        clerk, ccsrf = self.login("clerk", "clerk-pass-123")
        admin.post("/portal/maintenance", data={"csrf_token": acsrf, "action": "on"})
        try:
            r = clerk.post("/api/ask", json={"question": "How many personnel in each unit?"},
                           headers={"X-CSRF-Token": ccsrf})
            self.assertEqual(r.status_code, 503)
            self.assertIn("Repair mode is on", clerk.get("/").get_data(as_text=True))
            r = admin.post("/api/ask", json={"question": "How many personnel in each unit?"},
                           headers={"X-CSRF-Token": acsrf})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(clerk.get("/portal/maintenance").status_code, 403)
        finally:
            admin.post("/portal/maintenance", data={"csrf_token": acsrf, "action": "off"})
        self.assertIn("repair_mode_on", {e["status"] for e in self.store.audit_entries()})

    def test_health_report_is_redacted(self):
        admin, _ = self.login("boss", "boss-pass-123")
        page = admin.get("/portal/maintenance?check=1").get_data(as_text=True)
        self.assertIn("server reachable", page)
        report = admin.get("/portal/maintenance/report.md").get_data(as_text=True)
        self.assertIn("connected", report)
        for secret in ("very-secret-api-key", "boss", "clerk", self.db_path, "127.0.0.1", "Sharma"):
            self.assertNotIn(secret, report, secret)


if __name__ == "__main__":
    unittest.main()
