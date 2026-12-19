"""Connects to a database and runs an already-validated SELECT in read-only mode,
with a row limit and a time limit. Every run is rolled back, never committed.
"""

from __future__ import annotations

import datetime as dt
import decimal
import threading
import time
import uuid
from dataclasses import dataclass, field

from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Engine

DB_TYPES = {
    # key: (label, sqlalchemy drivername, default port)
    "postgresql": ("PostgreSQL", "postgresql+psycopg2", 5432),
    "mysql": ("MySQL", "mysql+pymysql", 3306),
    "mariadb": ("MariaDB", "mariadb+pymysql", 3306),
    "mssql": ("SQL Server", "mssql+pymssql", 1433),
    "mssql_odbc": ("SQL Server (ODBC driver)", "mssql+pyodbc", 1433),
    "oracle": ("Oracle", "oracle+oracledb", 1521),
    "sqlite": ("SQLite file", "sqlite", 0),
}


@dataclass
class DBSettings:
    """Connection details for one database (as stored by the portal)."""
    db_type: str
    host: str = ""
    port: int = 0
    database: str = ""
    username: str = ""
    password: str = ""
    options: dict = field(default_factory=dict)   # extra URL query options
    key: str = ""                                 # cache key (id + updated time)


def build_url(s: DBSettings) -> URL:
    if s.db_type not in DB_TYPES:
        raise ValueError(f"Unknown database type: {s.db_type}")
    _, driver, default_port = DB_TYPES[s.db_type]
    if s.db_type == "sqlite":
        return URL.create("sqlite", database=f"file:{s.database}",
                          query={"mode": "ro", "uri": "true"})
    query = {k: str(v) for k, v in (s.options or {}).items() if str(k).strip()}
    database = s.database or None
    if s.db_type == "mssql_odbc":
        query.setdefault("driver", "ODBC Driver 18 for SQL Server")
        query.setdefault("TrustServerCertificate", "yes")
    if s.db_type == "oracle" and s.database:
        query.setdefault("service_name", s.database)
        database = None
    return URL.create(driver, username=s.username or None, password=s.password or None,
                      host=s.host or None, port=int(s.port or default_port) or None,
                      database=database, query=query)


def dialect_of(s: DBSettings) -> str:
    return {"mssql_odbc": "mssql", "mariadb": "mysql"}.get(s.db_type, s.db_type)


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list]
    truncated: bool
    duration_ms: int
    result_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


class ExecutionError(RuntimeError):
    pass


class Executor:
    """Keeps one connection pool per database and runs queries safely."""

    def __init__(self):
        self._engines: dict[str, Engine] = {}
        self._lock = threading.Lock()

    def engine(self, s: DBSettings, timeout_seconds: int = 30) -> Engine:
        cache_key = s.key or repr(build_url(s))
        with self._lock:
            eng = self._engines.get(cache_key)
            if eng is None:
                connect_args = {}
                if s.db_type == "mssql":
                    connect_args = {"timeout": timeout_seconds, "login_timeout": 15}
                elif s.db_type in ("postgresql",):
                    connect_args = {"connect_timeout": 15}
                elif s.db_type in ("mysql", "mariadb"):
                    connect_args = {"connect_timeout": 15, "read_timeout": timeout_seconds + 5}
                elif s.db_type == "sqlite":
                    connect_args = {"check_same_thread": False}
                eng = create_engine(build_url(s), pool_pre_ping=True, pool_size=3, max_overflow=2,
                                    connect_args=connect_args) if s.db_type != "sqlite" else \
                    create_engine(build_url(s), connect_args=connect_args)
                self._engines[cache_key] = eng
            return eng

    def forget(self, prefix: str):
        with self._lock:
            for k in [k for k in self._engines if k.startswith(prefix)]:
                self._engines.pop(k).dispose()

    # ------------------------------------------------------------------ run
    def run(self, s: DBSettings, sql: str, max_rows: int, timeout_seconds: int) -> QueryResult:
        eng = self.engine(s, timeout_seconds)
        dialect = dialect_of(s)
        start = time.monotonic()
        conn = eng.raw_connection()
        try:
            dbapi = conn.dbapi_connection
            cur = dbapi.cursor()
            try:
                _prepare_readonly(dialect, s.db_type, dbapi, cur, timeout_seconds)
                cur.execute(sql)
                columns = [d[0] for d in (cur.description or [])]
                raw = cur.fetchmany(max_rows + 1) if columns else []
            finally:
                try:
                    cur.close()
                except Exception:  # noqa: BLE001
                    pass
                _cleanup(dialect, dbapi)
        except ExecutionError:
            raise
        except Exception as e:  # noqa: BLE001
            msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            if "interrupted" in msg.lower() or "timeout" in msg.lower() or "canceling statement" in msg.lower() \
                    or "max_execution_time" in msg.lower() or "max_statement_time" in msg.lower():
                msg = f"The query took longer than {timeout_seconds} seconds and was stopped. ({msg})"
            raise ExecutionError(msg) from e
        finally:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            conn.close()
        truncated = len(raw) > max_rows
        rows = [[_jsonable(v) for v in r] for r in raw[:max_rows]]
        return QueryResult(columns, rows, truncated, int((time.monotonic() - start) * 1000))

    def stream(self, s: DBSettings, sql: str, max_rows: int, timeout_seconds: int, batch: int = 5000):
        """Yield the column names, then lists of rows, for a large export. Read-only, rolled back."""
        eng = self.engine(s, timeout_seconds)
        dialect = dialect_of(s)
        conn = eng.raw_connection()
        try:
            dbapi = conn.dbapi_connection
            setup = dbapi.cursor()
            _prepare_readonly(dialect, s.db_type, dbapi, setup, timeout_seconds)
            if dialect == "postgresql":
                cur = dbapi.cursor(name="chanakya_export")   # server-side cursor: rows arrive in batches
                cur.itersize = batch
            elif dialect == "mysql":
                import pymysql.cursors
                cur = dbapi.cursor(pymysql.cursors.SSCursor)
            else:
                cur = setup
            try:
                cur.execute(sql)
                rows = cur.fetchmany(min(batch, max_rows))   # a server-side cursor knows its columns only now
                yield [d[0] for d in (cur.description or [])]
                sent = 0
                while rows:
                    sent += len(rows)
                    yield [[_jsonable(v) for v in r] for r in rows]
                    if sent >= max_rows:
                        break
                    rows = cur.fetchmany(min(batch, max_rows - sent))
            except Exception as e:  # noqa: BLE001
                msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
                raise ExecutionError(msg) from e
            finally:
                for c in {id(cur): cur, id(setup): setup}.values():
                    try:
                        c.close()
                    except Exception:  # noqa: BLE001
                        pass
                _cleanup(dialect, dbapi)
        finally:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            conn.close()

    def test_connection(self, s: DBSettings) -> str:
        eng = self.engine(s)
        with eng.connect() as c:
            c.exec_driver_sql({"oracle": "SELECT 1 FROM dual"}.get(dialect_of(s), "SELECT 1"))
            c.rollback()
        return "Connected."

    def write_access_check(self, s: DBSettings) -> tuple[bool | None, str]:
        """Best effort: does this login have rights to change data?
        Returns (True=can write / False=read-only / None=unknown, message)."""
        d = dialect_of(s)
        if d == "sqlite":
            return False, "The SQLite file is opened in read-only mode."
        checks = {
            "postgresql": (
                "SELECT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)::int"
                " + (SELECT count(*) FROM information_schema.table_privileges"
                "    WHERE grantee = current_user AND privilege_type IN ('INSERT','UPDATE','DELETE','TRUNCATE'))"
                " + (SELECT count(*) FROM pg_tables WHERE tableowner = current_user"
                "    AND schemaname NOT IN ('pg_catalog','information_schema'))"
            ),
            "mssql": (
                "SELECT ISNULL(IS_SRVROLEMEMBER('sysadmin'),0) + ISNULL(IS_ROLEMEMBER('db_owner'),0)"
                " + ISNULL(IS_ROLEMEMBER('db_datawriter'),0) + ISNULL(IS_ROLEMEMBER('db_ddladmin'),0)"
                " + HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE','INSERT')"
                " + HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE','UPDATE')"
                " + HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE','DELETE')"
            ),
            "oracle": (
                "SELECT (SELECT count(*) FROM session_privs WHERE privilege IN"
                " ('INSERT ANY TABLE','UPDATE ANY TABLE','DELETE ANY TABLE','DROP ANY TABLE','ALTER ANY TABLE'))"
                " + (SELECT count(*) FROM user_tab_privs WHERE privilege IN ('INSERT','UPDATE','DELETE'))"
                " + (SELECT count(*) FROM user_tables) FROM dual"
            ),
        }
        eng = self.engine(s)
        try:
            with eng.connect() as c:
                if d == "mysql":
                    grants = " ".join(str(r[0]) for r in c.exec_driver_sql("SHOW GRANTS").fetchall()).upper()
                    c.rollback()
                    bad = [w for w in ("ALL PRIVILEGES", "INSERT", "UPDATE", "DELETE", "DROP", "ALTER",
                                       "CREATE", "FILE", "SUPER") if w in grants]
                    if bad:
                        return True, "This login can change data (" + ", ".join(bad) + "). Use a read-only login."
                    return False, "This login has read-only rights."
                n = c.exec_driver_sql(checks[d]).scalar()
                c.rollback()
        except Exception as e:  # noqa: BLE001
            return None, f"Could not check the login's rights: {str(e).splitlines()[0][:200]}"
        if n and int(n) > 0:
            return True, "This login can change data or owns tables. Use a read-only login."
        return False, "This login has read-only rights."


def _prepare_readonly(dialect: str, db_type: str, dbapi, cur, timeout: int):
    deadline = time.monotonic() + timeout
    try:
        dbapi.rollback()  # start from a clean transaction (a pool ping may have opened one)
    except Exception:  # noqa: BLE001
        pass
    if dialect == "sqlite":
        cur.execute("PRAGMA query_only = ON")
        dbapi.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
    elif dialect == "postgresql":
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(f"SET LOCAL statement_timeout = {int(timeout * 1000)}")
    elif dialect == "mysql":
        try:
            cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {int(timeout * 1000)}")
        except Exception:  # noqa: BLE001 - MariaDB uses another name
            cur.execute(f"SET SESSION max_statement_time = {int(timeout)}")
        cur.execute("SET SESSION TRANSACTION READ ONLY")
        cur.execute("START TRANSACTION READ ONLY")
    elif dialect == "mssql":
        if db_type == "mssql_odbc":
            dbapi.timeout = int(timeout)
        cur.execute(f"SET LOCK_TIMEOUT {int(timeout * 1000)}")
    elif dialect == "oracle":
        dbapi.call_timeout = int(timeout * 1000)
        cur.execute("SET TRANSACTION READ ONLY")


def _cleanup(dialect: str, dbapi):
    if dialect == "sqlite":
        try:
            dbapi.set_progress_handler(None, 0)
        except Exception:  # noqa: BLE001
            pass


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() and abs(v) < 2**53 else float(v)
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat(sep=" ") if isinstance(v, dt.datetime) else v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"<binary {len(bytes(v))} bytes>"
    if isinstance(v, dt.timedelta):
        return str(v)
    return str(v)
