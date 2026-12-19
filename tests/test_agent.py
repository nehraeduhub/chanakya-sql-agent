import unittest

from chanakya.agent import Agent, AgentOptions, DatabaseProfile, parse_examples
from chanakya.executor import DBSettings, Executor, ExecutionError
from chanakya.llm import LLMConfig

from . import fake_llm
from .helpers import make_demo_db, tmpdir


class AgentFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tmpdir()
        cls.db_path = make_demo_db(cls.tmp.name)
        cls.srv, cls.url = fake_llm.start()
        cls.db = DatabaseProfile("Demo", DBSettings("sqlite", database=cls.db_path, key="demo"),
                                 notes="status S = serving")
        cls.agent = Agent()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.tmp.cleanup()

    def ask(self, q, provider="ollama", **opts):
        events = []
        r = self.agent.ask(q, self.db, LLMConfig(provider=provider, base_url=self.url),
                           AgentOptions(**opts), emit=events.append)
        return r, events

    def test_answers_with_both_server_types(self):
        for provider in ("ollama", "openai"):
            r, ev = self.ask("How many personnel in each unit?", provider)
            self.assertEqual(r.status, "ok", r.error)
            self.assertEqual(len(r.result.rows), 6)
            self.assertEqual(r.result.columns, ["unit_name", "personnel"])
            types = [e["type"] for e in ev]
            self.assertEqual(types[0], "step")
            self.assertIn("result", types)
            self.assertEqual(types[-1], "done")

    def test_retry_after_database_error(self):
        r, ev = self.ask("rank wise count")
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.attempts, 2)
        self.assertIn("db_error", [e["type"] for e in ev])

    def test_no_retry_means_error(self):
        r, _ = self.ask("rank wise count", max_retries=0)
        self.assertEqual(r.status, "error")
        self.assertIn("rank_name", r.error)

    def test_write_attempts_are_blocked_and_never_run(self):
        r, ev = self.ask("delete everyone")
        self.assertEqual(r.status, "blocked")
        self.assertNotIn("result", [e["type"] for e in ev])
        # data still there
        qr = Executor().run(self.db.settings, "SELECT COUNT(*) FROM personnel", 10, 5)
        self.assertEqual(qr.rows[0][0], 200)

    def test_cannot_answer(self):
        r, _ = self.ask("what is the weather")
        self.assertEqual(r.status, "cannot_answer")

    def test_row_limit(self):
        r, _ = self.ask("show all personnel", max_rows=25)
        self.assertEqual(len(r.result.rows), 25)
        self.assertTrue(r.result.truncated)

    def test_summary(self):
        r, ev = self.ask("How many personnel in each unit?", summarize_results=True)
        self.assertTrue(r.answer)
        self.assertIn("answer", [e["type"] for e in ev])

    def test_model_never_sees_personal_data(self):
        fake_llm.Handler.calls.clear()
        self.ask("How many personnel in each unit?")
        sent = str(fake_llm.Handler.calls)
        self.assertIn("personnel", sent)            # schema is sent
        self.assertIn("'S', ", sent)                 # short code values are sent
        for private in ("Sharma", "Yadav", "10001", "2003-"):   # names, ids, dates are not
            self.assertNotIn(private, sent)

    def test_with_code_learning_off_no_values_are_sent(self):
        db = DatabaseProfile("Demo", DBSettings("sqlite", database=self.db_path, key="nocodes"), profile_values=False)
        fake_llm.Handler.calls.clear()
        self.agent.ask("How many personnel in each unit?", db, LLMConfig(base_url=self.url),
                       AgentOptions(summarize_results=False))
        self.assertNotIn("Alpha Battalion", str(fake_llm.Handler.calls))

    def test_unreachable_model(self):
        r = self.agent.ask("x", self.db, LLMConfig(base_url="http://127.0.0.1:9", timeout_seconds=3), AgentOptions())
        self.assertEqual(r.status, "llm_error")

    def test_run_typed_sql(self):
        r = self.agent.run_sql("SELECT COUNT(*) AS n FROM units", self.db, AgentOptions())
        self.assertEqual(r.status, "ok")
        r = self.agent.run_sql("DELETE FROM units", self.db, AgentOptions())
        self.assertEqual(r.status, "blocked")

    def test_executor_refuses_writes_even_without_validator(self):
        # second line of defence: the SQLite file is opened read-only
        with self.assertRaises(ExecutionError):
            Executor().run(self.db.settings, "DELETE FROM units", 10, 5)

    def test_time_limit(self):
        slow = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
                "SELECT COUNT(*) FROM c")
        with self.assertRaises(ExecutionError) as cm:
            Executor().run(self.db.settings, slow, 10, 1)
        self.assertIn("longer than 1 seconds", str(cm.exception))

    def test_examples_parsing(self):
        ex = parse_examples("Q: one?\nSQL: SELECT 1\n  FROM units\n\nQ: two?\nSQL: SELECT 2\n")
        self.assertEqual(len(ex), 2)
        self.assertIn("FROM units", ex[0].sql)


if __name__ == "__main__":
    unittest.main()


class LearnedCodes(unittest.TestCase):
    def test_sqlite_sampling_and_privacy(self):
        from chanakya.values import is_sensitive
        with tmpdir() as t:
            db = DatabaseProfile("Demo", DBSettings("sqlite", database=make_demo_db(t), key="codes"))
            cat = Agent().catalog(db)
            cols = {c.name: c for c in cat.get("personnel").columns}
            self.assertEqual(set(cols["status"].values), {"S", "R", "T"})
            self.assertEqual(cols["name"].values, [])
            units = {c.name: c for c in cat.get("units").columns}
            self.assertIn("IT Wing", units["unit_name"].values)
            db_off = DatabaseProfile("Demo", DBSettings("sqlite", database=db.settings.database, key="off"),
                                     profile_values=False)
            self.assertNotIn("values:", Agent().catalog(db_off).to_text())
        for col in ("full_name", "FatherName", "mobile_no", "aadhaar_no", "emp_address", "dob", "basic_pay"):
            self.assertTrue(is_sensitive(col), col)
        for col in ("unit_name", "status", "rank_code", "frontier_name", "leave_type", "gender"):
            self.assertFalse(is_sensitive(col), col)
        self.assertTrue(is_sensitive("unit_code", ["unit_code"]))


class CountQuery(unittest.TestCase):
    def test_count_sql_drops_order_by(self):
        from chanakya.validator import QueryValidator
        v = QueryValidator("tsql", known_tables={"personnel"})
        c = v.count_sql("SELECT name FROM personnel ORDER BY name")
        self.assertNotIn("ORDER", c.upper())
        self.assertIn("COUNT", c.upper())
        self.assertIsNone(v.count_sql("SELECT TOP 5 name FROM personnel"))
