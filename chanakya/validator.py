"""Checks every generated query before it runs. Only a single read-only SELECT may pass.

This is the code-level guard. It works together with (not instead of) a read-only
database login: use both.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

# SQLAlchemy dialect name -> sqlglot dialect name
DIALECTS = {
    "sqlite": "sqlite",
    "postgresql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    "mssql": "tsql",
    "oracle": "oracle",
}

# Statement / clause types that must never appear anywhere in the tree.
_FORBIDDEN_NODES = tuple(
    getattr(exp, n) for n in (
        "Insert", "Update", "Delete", "Drop", "Create", "Alter", "Merge", "Command",
        "Into", "Lock", "TruncateTable", "Set", "Use", "Transaction", "Commit", "Rollback",
        "Pragma", "Copy", "LoadData", "Execute", "Grant", "Revoke", "Kill", "Analyze",
        "Cache", "Uncache", "Refresh", "Detach", "Attach", "Declare", "Show", "Describe",
    ) if hasattr(exp, n)
)

# Keywords that are never needed in a read-only answer. Checked on tokens, so the
# same word inside a string literal ('Deleted') or a quoted name does not trip it.
_FORBIDDEN_KEYWORDS = {
    "INSERT", "UPDATE", "DELETE", "DROP", "CREATE", "ALTER", "TRUNCATE", "MERGE",
    "GRANT", "REVOKE", "EXEC", "EXECUTE", "CALL", "INTO", "COPY", "ATTACH", "DETACH",
    "PRAGMA", "VACUUM", "REINDEX", "SHUTDOWN", "KILL", "WAITFOR", "BACKUP", "RESTORE",
    "DBCC", "BULK", "OUTFILE", "DUMPFILE", "LOAD", "HANDLER", "LOCK", "UNLOCK",
    "COMMIT", "ROLLBACK", "SAVEPOINT", "DECLARE", "OPENQUERY", "OPENROWSET",
    "OPENDATASOURCE", "OPENXML", "IMPORT", "REPLACE_INTO", "SET", "USE",
}

# Functions that read files, run commands, sleep, or reach other servers.
_FORBIDDEN_FUNCTIONS = {
    # PostgreSQL
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file", "pg_sleep",
    "pg_sleep_for", "pg_sleep_until", "pg_terminate_backend", "pg_cancel_backend",
    "pg_reload_conf", "pg_rotate_logfile", "lo_import", "lo_export", "lo_get", "lo_put",
    "dblink", "dblink_exec", "dblink_connect", "set_config", "current_setting",
    "pg_advisory_lock", "txid_current", "pg_logical_emit_message",
    # MySQL / MariaDB
    "load_file", "sleep", "benchmark", "get_lock", "release_lock", "sys_exec", "sys_eval",
    # SQL Server
    "xp_cmdshell", "xp_regread", "xp_dirtree", "xp_fileexist", "sp_executesql",
    "sp_oacreate", "sp_configure", "openrowset", "opendatasource", "openquery", "openxml",
    # Oracle
    "dbms_pipe", "utl_http", "utl_file", "utl_inaddr", "dbms_lock", "dbms_xmlgen",
    "dbms_java", "sys_context",
    # SQLite
    "load_extension", "readfile", "writefile", "edit", "fts3_tokenizer",
}

# System catalogs the model has no reason to read.
_SYSTEM_SCHEMAS = {
    "information_schema", "pg_catalog", "pg_toast", "mysql", "performance_schema", "sys",
    "master", "msdb", "tempdb", "model", "sysibm",
}
_SYSTEM_TABLE_PREFIXES = ("pg_", "sqlite_", "sys", "dba_", "all_", "user_", "v$", "gv$")


@dataclass
class ValidationResult:
    ok: bool
    sql: str = ""                 # SQL to execute (may have a row limit added)
    original: str = ""            # the checked SQL without the added row limit
    reason: str = ""
    tables: list[str] = field(default_factory=list)


class QueryValidator:
    def __init__(self, dialect: str, known_tables: set[str] | None = None,
                 blocked_tables: list[str] | None = None, extra_blocked_functions: list[str] | None = None,
                 allow_cross_database: bool = False, max_rows: int = 500,
                 add_row_limit: bool = True):
        self.dialect = DIALECTS.get(dialect, dialect)
        self.known_tables = {t.lower() for t in (known_tables or set())}
        self.blocked_tables = {t.lower() for t in (blocked_tables or [])}
        self.blocked_functions = _FORBIDDEN_FUNCTIONS | {f.lower() for f in (extra_blocked_functions or [])}
        self.allow_cross_database = allow_cross_database
        self.max_rows = max_rows
        self.add_row_limit = add_row_limit

    def validate(self, sql: str) -> ValidationResult:
        sql = (sql or "").strip()
        while sql.endswith(";"):
            sql = sql[:-1].rstrip()
        if not sql:
            return ValidationResult(False, reason="The query is empty.")
        if len(sql) > 20000:
            return ValidationResult(False, reason="The query is too long.")
        if "\x00" in sql:
            return ValidationResult(False, reason="The query contains a null byte.")

        # 1. token scan for forbidden keywords (ignores strings and quoted names)
        try:
            tokens = sqlglot.tokenize(sql, read=self.dialect)
        except (TokenError, Exception) as e:  # noqa: BLE001
            return ValidationResult(False, reason=f"Could not read the query: {e}")
        semis = 0
        for t in tokens:
            tt = t.token_type.name
            if tt in ("STRING", "IDENTIFIER", "NATIONAL_STRING", "RAW_STRING", "HEREDOC_STRING",
                      "BYTE_STRING", "BIT_STRING", "HEX_STRING"):
                continue
            if tt == "SEMICOLON":
                semis += 1
                continue
            word = t.text.upper()
            if word in _FORBIDDEN_KEYWORDS:
                return ValidationResult(False, reason=f"'{word}' is not allowed. Only read-only SELECT queries can run.")
        if semis:
            return ValidationResult(False, reason="Only one statement is allowed (no ';' inside the query).")

        # 2. parse and check the tree
        try:
            statements = [s for s in sqlglot.parse(sql, read=self.dialect) if s is not None]
        except ParseError as e:
            first = str(e).splitlines()[0] if str(e) else "parse error"
            return ValidationResult(False, reason=f"The query is not valid SQL for this database ({first}).")
        if len(statements) != 1:
            return ValidationResult(False, reason="Only one statement is allowed.")
        root = statements[0]
        while isinstance(root, exp.Subquery):
            root = root.this
        if not isinstance(root, (exp.Select, exp.SetOperation)):
            return ValidationResult(False, reason=f"Only SELECT queries can run, not {type(root).__name__.upper()}.")

        cte_names = {c.alias_or_name.lower() for c in root.find_all(exp.CTE)}
        tables: list[str] = []
        for node in root.walk():
            if isinstance(node, _FORBIDDEN_NODES):
                return ValidationResult(False, reason=f"{type(node).__name__.upper()} is not allowed in a read-only query.")
            if isinstance(node, (exp.Anonymous, exp.Func)):
                fname = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
                fname = fname.split(".")[-1]
                if fname in self.blocked_functions:
                    return ValidationResult(False, reason=f"The function {fname}() is not allowed.")
            if isinstance(node, exp.Table):
                err, used = self._check_table(node, cte_names)
                if err:
                    return ValidationResult(False, reason=err)
                if used:
                    tables.append(used)

        final_sql = sql
        if self.add_row_limit and isinstance(root, exp.Select) and not root.args.get("limit") \
                and not root.args.get("fetch"):
            try:
                final_sql = root.limit(self.max_rows + 1).sql(dialect=self.dialect)
            except Exception:  # noqa: BLE001 - keep the original if the rewrite fails
                final_sql = sql
        return ValidationResult(True, sql=final_sql, original=sql, tables=sorted(set(tables)))

    def count_sql(self, sql: str) -> str | None:
        """SELECT COUNT(*) over an already-validated query (ORDER BY removed), or None."""
        try:
            root = sqlglot.parse_one(sql, read=self.dialect)
            while isinstance(root, exp.Subquery):
                root = root.this
            root = root.copy()
            root.set("order", None)
            if isinstance(root, exp.Select) and (root.args.get("limit") or root.args.get("fetch")):
                return None  # the query already limits itself; its count is the row count
            return exp.select("COUNT(*)").from_(root.subquery("chanakya_count")).sql(dialect=self.dialect)
        except Exception:  # noqa: BLE001
            return None

    def _check_table(self, node: exp.Table, cte_names: set[str]) -> tuple[str, str]:
        """Return (error, table_name). error is "" when the table is fine."""
        name = node.name
        if not name:
            # table-valued function like OPENROWSET(...) is caught by the function check;
            # anything else without a name is refused.
            if isinstance(node.this, (exp.Anonymous, exp.Func)):
                return "", ""
            return "Unsupported table expression in the query.", ""
        low = name.lower()
        schema = (node.db or "").lower()
        catalog = (node.catalog or "").lower()
        if low in cte_names and not schema:
            return "", ""
        if any(isinstance(p, exp.Dot) for p in node.parts) or (catalog and not self.allow_cross_database):
            return f"Queries on another database or linked server ({node.sql()}) are not allowed.", ""
        if schema in _SYSTEM_SCHEMAS or (not self.known_tables and low.startswith(_SYSTEM_TABLE_PREFIXES)):
            return f"System tables ({node.sql()}) are not allowed.", ""
        full = f"{schema}.{low}" if schema else low
        if low in self.blocked_tables or full in self.blocked_tables:
            return f"The table {name} is blocked by the administrator.", ""
        if self.known_tables and low not in self.known_tables and full not in self.known_tables:
            return f"The table {node.sql()} does not exist or is not allowed. Use only the tables listed in the schema.", ""
        return "", full


_SQL_BLOCK = re.compile(r"```(?:sql|SQL|tsql|postgresql|mysql)?\s*\n?(.*?)```", re.DOTALL)


def extract_sql(text: str) -> str:
    """Pull the SQL out of a model reply (code block, or the first SELECT/WITH onward)."""
    text = (text or "").strip()
    m = _SQL_BLOCK.search(text)
    if m:
        return m.group(1).strip()
    m = re.search(r"\b(WITH|SELECT)\b", text, re.IGNORECASE)
    if m:
        return text[m.start():].strip().split("\n\n")[0].strip()
    return text
