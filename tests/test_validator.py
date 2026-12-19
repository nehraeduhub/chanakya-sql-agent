import unittest

from chanakya.validator import QueryValidator, extract_sql

KNOWN = {"personnel", "units", "leave_applications", "dbo.personnel"}


def check(sql, dialect="postgres", **kw):
    return QueryValidator(dialect, known_tables=KNOWN, **kw).validate(sql)


class AllowedQueries(unittest.TestCase):
    def test_plain_select(self):
        self.assertTrue(check("SELECT name FROM personnel WHERE status = 'S'").ok)

    def test_words_inside_strings_are_fine(self):
        r = check("SELECT name FROM personnel WHERE status = 'Deleted; DROP TABLE x'")
        self.assertTrue(r.ok, r.reason)

    def test_cte_union_subquery(self):
        self.assertTrue(check("WITH a AS (SELECT unit_id FROM personnel) SELECT * FROM a").ok)
        self.assertTrue(check("SELECT unit_id FROM units UNION SELECT unit_id FROM personnel").ok)
        self.assertTrue(check("(SELECT name FROM personnel)").ok)
        self.assertTrue(check("SELECT * FROM units WHERE unit_id IN (SELECT unit_id FROM personnel)").ok)

    def test_column_names_that_contain_keywords(self):
        self.assertTrue(check("SELECT update_date, created_by, deleted_flag FROM personnel").ok)

    def test_tsql_top_and_schema(self):
        r = check("SELECT TOP 5 name FROM dbo.personnel ORDER BY name", "tsql")
        self.assertTrue(r.ok, r.reason)

    def test_trailing_semicolon(self):
        self.assertTrue(check("SELECT 1 FROM units;").ok)

    def test_row_limit_added(self):
        r = check("SELECT name FROM personnel", max_rows=100)
        self.assertIn("LIMIT 101", r.sql)
        r = check("SELECT name FROM personnel", "tsql", max_rows=100)
        self.assertIn("TOP 101", r.sql)
        r = check("SELECT name FROM personnel", "oracle", max_rows=100)
        self.assertIn("FETCH FIRST 101 ROWS ONLY", r.sql)
        r = check("SELECT name FROM personnel LIMIT 5", max_rows=100)
        self.assertNotIn("101", r.sql)


class BlockedQueries(unittest.TestCase):
    CASES = [
        ("postgres", "DELETE FROM personnel"),
        ("postgres", "UPDATE personnel SET name = 'x'"),
        ("postgres", "INSERT INTO units VALUES (9, 'x', 'y', 'z')"),
        ("postgres", "DROP TABLE personnel"),
        ("postgres", "TRUNCATE personnel"),
        ("postgres", "SELECT 1 FROM units; DROP TABLE personnel"),
        ("postgres", "SELECT * FROM personnel FOR UPDATE"),
        ("postgres", "SELECT pg_read_file('/etc/passwd')"),
        ("postgres", "SELECT pg_sleep(100)"),
        ("postgres", "COPY personnel TO '/tmp/x'"),
        ("postgres", "SELECT * FROM information_schema.tables"),
        ("postgres", "SELECT * FROM pg_catalog.pg_shadow"),
        ("postgres", "SELECT * FROM secret_table"),
        ("postgres", "SET ROLE postgres"),
        ("postgres", "CALL do_something()"),
        ("tsql", "EXEC xp_cmdshell 'dir'"),
        ("tsql", "SELECT * INTO backup_copy FROM personnel"),
        ("tsql", "SELECT * FROM OPENROWSET('SQLNCLI', 'x', 'select 1')"),
        ("tsql", "SELECT * FROM linked.db.dbo.personnel"),
        ("tsql", "WAITFOR DELAY '00:00:10'"),
        ("tsql", "SELECT * FROM master.dbo.sysdatabases"),
        ("mysql", "SELECT * FROM personnel INTO OUTFILE '/tmp/x'"),
        ("mysql", "SELECT load_file('/etc/passwd')"),
        ("mysql", "SELECT sleep(10)"),
        ("mysql", "SELECT benchmark(1000000, md5('x'))"),
        ("sqlite", "ATTACH DATABASE '/tmp/x.db' AS x"),
        ("sqlite", "PRAGMA writable_schema = 1"),
        ("sqlite", "SELECT load_extension('evil')"),
        ("oracle", "SELECT utl_http.request('http://x') FROM dual"),
        ("postgres", ""),
        ("postgres", "this is not sql"),
    ]

    def test_all_blocked(self):
        for dialect, sql in self.CASES:
            with self.subTest(sql=sql):
                r = check(sql, dialect)
                self.assertFalse(r.ok, f"should be blocked: {sql}")
                self.assertTrue(r.reason)

    def test_blocked_table(self):
        self.assertFalse(check("SELECT * FROM units", blocked_tables=["units"]).ok)

    def test_cross_database_switch(self):
        self.assertFalse(check("SELECT * FROM otherdb.dbo.personnel", "tsql").ok)


class Extract(unittest.TestCase):
    def test_code_block(self):
        self.assertEqual(extract_sql("Sure:\n```sql\nSELECT 1;\n```\nDone"), "SELECT 1;")

    def test_bare(self):
        self.assertEqual(extract_sql("SELECT a FROM b"), "SELECT a FROM b")

    def test_text_before(self):
        self.assertTrue(extract_sql("The query is SELECT a FROM b").startswith("SELECT"))


if __name__ == "__main__":
    unittest.main()
