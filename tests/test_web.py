import json
import re
import unittest

from chanakya.web import create_app

from . import fake_llm
from .helpers import make_demo_db, tmpdir


class Portal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tmpdir()
        cls.db_path = make_demo_db(cls.tmp.name)
        cls.srv, cls.url = fake_llm.start()
        cls.app = create_app(cls.tmp.name + "/data")
        cls.store = cls.app.extensions["chanakya_store"]
        cls.store.create_user("admin", "admin-pass-123", "admin")
        cls.store.create_user("viewer", "viewer-pass-123", "user")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.tmp.cleanup()

    def login(self, user="admin", pw="admin-pass-123"):
        c = self.app.test_client()
        page = c.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        r = c.post("/login", data={"username": user, "password": pw, "csrf_token": token})
        self.assertEqual(r.status_code, 302, r.get_data(as_text=True)[:300])
        page = c.get("/").get_data(as_text=True)
        csrf = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
        return c, csrf

    def setup_model_and_db(self, c, csrf):
        r = c.post("/portal/models/new", data={
            "csrf_token": csrf, "name": "Local Qwen", "provider": "ollama", "base_url": self.url,
            "model": "qwen2.5-coder:7b", "api_key": "secret-key-xyz", "disable_thinking": "1", "action": "save"})
        self.assertEqual(r.status_code, 302)
        r = c.post("/portal/databases/new", data={
            "csrf_token": csrf, "name": "Demo HR", "db_type": "sqlite", "database": self.db_path,
            "notes": "status S = serving", "action": "save"})
        self.assertEqual(r.status_code, 302)

    def stream(self, c, csrf, url, payload):
        r = c.post(url, data=json.dumps(payload), headers={"Content-Type": "application/json", "X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return [json.loads(l) for l in r.get_data(as_text=True).splitlines() if l.strip()]

    # ------------------------------------------------------------------ tests
    def test_01_login_required(self):
        c = self.app.test_client()
        self.assertEqual(c.get("/").status_code, 302)
        self.assertEqual(c.post("/api/ask", json={"question": "x"}).status_code, 401)

    def test_02_wrong_password_and_lockout(self):
        c = self.app.test_client()
        page = c.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        for _ in range(5):
            r = c.post("/login", data={"username": "admin", "password": "nope", "csrf_token": token},
                       environ_base={"REMOTE_ADDR": "10.9.9.9"})
            self.assertIn("Wrong username", r.get_data(as_text=True))
        r = c.post("/login", data={"username": "admin", "password": "admin-pass-123", "csrf_token": token},
                   environ_base={"REMOTE_ADDR": "10.9.9.9"})
        self.assertIn("Too many", r.get_data(as_text=True))

    def test_03_full_flow(self):
        c, csrf = self.login()
        self.setup_model_and_db(c, csrf)
        # secrets are not stored in plain text
        raw = (self.store.db_path).read_bytes()
        self.assertNotIn(b"secret-key-xyz", raw)
        # model test + model list
        mid = self.store.list_models()[0]["id"]
        j = c.post("/portal/models/test", data={"csrf_token": csrf, "id": mid, "provider": "ollama",
                                                "base_url": self.url, "model": "qwen2.5-coder:7b"}).get_json()
        self.assertTrue(j["ok"], j)
        self.assertIn("qwen3:8b", j["models"])
        # db test
        j = c.post("/portal/databases/test", data={"csrf_token": csrf, "db_type": "sqlite",
                                                   "database": self.db_path}).get_json()
        self.assertTrue(j["ok"], j)
        self.assertIn("personnel", j["tables"])
        self.assertFalse(j["can_write"])
        # ask
        ev = self.stream(c, csrf, "/api/ask", {"question": "How many personnel in each unit?"})
        res = [e for e in ev if e["type"] == "result"][0]
        self.assertEqual(len(res["rows"]), 6)
        self.assertEqual(ev[-1]["type"], "done")
        # follow-up with history
        ev = self.stream(c, csrf, "/api/ask", {"question": "rank wise count",
                                               "history": [{"question": "q", "sql": "SELECT 1"}]})
        self.assertEqual(ev[-1]["status"], "ok")
        # blocked
        ev = self.stream(c, csrf, "/api/ask", {"question": "delete all records"})
        self.assertEqual(ev[-1]["status"], "blocked")
        # typed SQL, still validated
        ev = self.stream(c, csrf, "/api/run", {"sql": "DROP TABLE units"})
        self.assertEqual(ev[-1]["status"], "blocked")
        ev = self.stream(c, csrf, "/api/run", {"sql": "SELECT COUNT(*) AS n FROM units"})
        self.assertEqual([e for e in ev if e["type"] == "result"][0]["rows"], [[6]])
        # schema
        j = c.get("/api/schema").get_json()
        self.assertIn("TABLE personnel", j["text"])
        # full export (admin), chat-only user refused
        r = c.post("/api/export", json={"sql": "SELECT irla_no, name FROM personnel"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 200)
        lines = r.get_data(as_text=True).splitlines()
        self.assertEqual(lines[0].lstrip("\ufeff"), "irla_no,name")
        self.assertEqual(len(lines), 201)
        r = c.post("/api/export", json={"sql": "DELETE FROM personnel"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 400)
        self.assertIn("export", {e["status"] for e in self.store.audit_entries()})
        # save example
        r = c.post("/api/examples", json={"question": "units?", "sql": "SELECT * FROM units"},
                   headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.get_json()["count"], 1)
        # audit
        entries = self.store.audit_entries()
        self.assertGreaterEqual(len(entries), 5)
        self.assertIn("blocked", {e["status"] for e in entries})
        page = c.get("/portal/audit").get_data(as_text=True)
        self.assertIn("How many personnel", page)
        # pages render
        for p in ("/portal/models", "/portal/databases", "/portal/settings", "/portal/users",
                  f"/portal/models/{mid}", f"/portal/databases/{self.store.list_databases()[0]['id']}"):
            self.assertEqual(c.get(p).status_code, 200, p)

    def test_04_csrf_required(self):
        c, csrf = self.login()
        r = c.post("/api/ask", json={"question": "x"})
        self.assertEqual(r.status_code, 400)
        r = c.post("/portal/settings", data={"max_rows": "5"})
        self.assertEqual(r.status_code, 400)

    def test_05_user_cannot_open_portal(self):
        c, csrf = self.login("viewer", "viewer-pass-123")
        self.assertEqual(c.get("/portal/databases").status_code, 403)
        self.assertEqual(c.post("/api/examples", json={}, headers={"X-CSRF-Token": csrf}).status_code, 403)
        self.assertEqual(c.post("/api/export", json={"sql": "SELECT 1"}, headers={"X-CSRF-Token": csrf}).status_code, 403)

    def test_06_cannot_add_own_store_as_database(self):
        c, csrf = self.login()
        r = c.post("/portal/databases/new", data={
            "csrf_token": csrf, "name": "sneaky", "db_type": "sqlite",
            "database": str(self.store.db_path), "action": "save"}, follow_redirects=True)
        self.assertIn("belongs to Chanakya", r.get_data(as_text=True))

    def test_07_settings_and_security_headers(self):
        c, csrf = self.login()
        r = c.post("/portal/settings", data={"csrf_token": csrf, "max_rows": "50", "query_timeout_seconds": "10",
                                             "max_retries": "1", "summarize_max_rows": "20", "max_schema_chars": "12000",
                                             "max_tables_in_prompt": "15", "history_turns": "3",
                                             "add_row_limit_to_sql": "1"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.store.settings()["max_rows"], "50")
        r = c.get("/")
        self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])


if __name__ == "__main__":
    unittest.main()
