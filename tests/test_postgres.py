"""Runs against a real PostgreSQL loaded with sample/make_pg_demo.sql (2 lakh made-up employees).

    CHANAKYA_TEST_PG_URL=postgresql://chanakya_ro:pass@127.0.0.1:5432/hrdemo python -m unittest tests.test_postgres

Skipped when the variable is not set. Use a read-only login, as in production.
"""

import os
import time
import unittest
from urllib.parse import urlparse

from chanakya.agent import Agent, AgentOptions, DatabaseProfile
from chanakya.executor import DBSettings, ExecutionError, Executor
from chanakya.llm import LLMConfig

from . import fake_llm

URL = os.environ.get("CHANAKYA_TEST_PG_URL")

RULES = [
    (("serving", "rank"), "SELECT rank_code, COUNT(*) AS employees FROM hr.employees WHERE status = 'S' "
                          "GROUP BY rank_code ORDER BY employees DESC", None),
    (("rajasthan", "list"), "SELECT irla_no, full_name, rank_code FROM hr.employees "
                            "WHERE home_state = 'Rajasthan' ORDER BY full_name", None),
    (("pending", "frontier"), "SELECT f.frontier_name, COUNT(*) AS pending FROM hr.leave_applications l "
                              "JOIN hr.employees e ON e.irla_no = l.irla_no JOIN hr.units u ON u.unit_id = e.unit_id "
                              "JOIN hr.frontiers f ON f.frontier_id = u.frontier_id WHERE l.status = 'P' "
                              "GROUP BY f.frontier_name ORDER BY pending DESC", None),
    (("retire", "next year"), "SELECT COUNT(*) AS retiring FROM hr.employees WHERE status = 'S' AND "
                              "date_of_birth + INTERVAL '60 years' BETWEEN CURRENT_DATE AND CURRENT_DATE + INTERVAL '1 year'", None),
]


@unittest.skipUnless(URL, "set CHANAKYA_TEST_PG_URL to run PostgreSQL tests")
class RealPostgres(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        u = urlparse(URL)
        cls.settings = DBSettings("postgresql", host=u.hostname, port=u.port or 5432, database=u.path.lstrip("/"),
                                  username=u.username or "", password=u.password or "", key="pgtest")
        cls.db = DatabaseProfile("HR (PostgreSQL)", cls.settings, schemas=["hr"])
        fake_llm.EXTRA_RULES[:0] = RULES
        cls.srv, cls.url = fake_llm.start()
        cls.agent = Agent()
        t0 = time.monotonic()
        cls.cat = cls.agent.catalog(cls.db)
        cls.catalog_seconds = time.monotonic() - t0

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        del fake_llm.EXTRA_RULES[:len(RULES)]

    def ask(self, q, **kw):
        ev = []
        r = self.agent.ask(q, self.db, LLMConfig(base_url=self.url), AgentOptions(**kw), emit=ev.append)
        return r, ev

    def test_schema_and_learned_codes(self):
        names = {t.full_name for t in self.cat.tables}
        self.assertTrue({"hr.employees", "hr.units", "hr.leave_applications"} <= names)
        emp = self.cat.get("hr.employees")
        cols = {c.name: c for c in emp.columns}
        self.assertEqual(set(cols["status"].values), {"S", "R", "V", "D"})
        self.assertIn("ASI", cols["rank_code"].values)
        self.assertIn("Rajasthan", cols["home_state"].values)
        self.assertEqual(cols["full_name"].values, [])   # personal: never read
        self.assertEqual(cols["mobile_no"].values, [])
        self.assertIn("values: ", self.cat.to_text())
        self.assertIn("S serving", self.cat.to_text())   # column comments are used
        print(f"\n  structure + codes read in {self.catalog_seconds:.2f}s")

    def test_group_count_on_2_lakh_rows(self):
        r, _ = self.ask("count of serving employees by rank")
        self.assertEqual(r.status, "ok", r.error)
        self.assertGreater(sum(row[1] for row in r.result.rows), 140000)
        print(f"  group-by over 2 lakh rows: {r.result.duration_ms} ms")

    def test_four_table_join(self):
        r, _ = self.ask("pending leave by frontier")
        self.assertEqual(r.status, "ok", r.error)
        self.assertEqual(len(r.result.rows), 15)

    def test_list_is_limited_and_counted(self):
        r, ev = self.ask("list employees from rajasthan", max_rows=500)
        self.assertEqual(r.status, "ok", r.error)
        self.assertEqual(len(r.result.rows), 500)
        self.assertTrue(r.result.truncated)
        self.assertGreater(r.total_rows, 10000)
        self.assertIn("total", [e["type"] for e in ev])
        self.assertIn("LIMIT 501", r.sql)

    def test_dates(self):
        r, _ = self.ask("how many retire next year")
        self.assertEqual(r.status, "ok", r.error)

    def test_full_export_streams_all_rows(self):
        t0 = time.monotonic()
        it = Executor().stream(self.settings, "SELECT irla_no, rank_code, unit_id FROM hr.employees", 300000, 60)
        cols = next(it)
        n = sum(len(b) for b in it)
        self.assertEqual(cols, ["irla_no", "rank_code", "unit_id"])
        self.assertEqual(n, 200000)
        print(f"  exported 2 lakh rows in {time.monotonic() - t0:.2f}s")

    def test_read_only_even_without_the_checker(self):
        with self.assertRaises(ExecutionError):
            Executor().run(self.settings, "DELETE FROM hr.leave_applications", 10, 10)

    def test_time_limit(self):
        t0 = time.monotonic()
        with self.assertRaises(ExecutionError) as cm:
            Executor().run(self.settings, "SELECT COUNT(*) FROM hr.employees a, hr.employees b", 10, 2)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn("longer than 2 seconds", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
