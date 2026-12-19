"""The portal's own storage: users, model servers, databases, settings and the audit log.

Kept in one SQLite file in the data folder. Passwords and API keys are encrypted
with a key file that never leaves the server (data/secret.key, readable only by
the service account). User passwords are stored as salted hashes.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from werkzeug.security import check_password_hash, generate_password_hash

from .executor import DBSettings
from .llm import LLMConfig

DEFAULT_SETTINGS = {
    "max_rows": "500",
    "query_timeout_seconds": "30",
    "max_retries": "2",
    "add_row_limit_to_sql": "1",
    "summarize_results": "1",
    "summarize_max_rows": "50",
    "max_schema_chars": "12000",
    "max_tables_in_prompt": "15",
    "history_turns": "3",
    "allow_cross_database": "0",
    "count_total": "1",
    "export_max_rows": "300000",
    "export_timeout_seconds": "180",
    "users_can_export": "0",
    "offline_only": "1",
    "maintenance_mode": "0",
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user', created_at REAL, last_login REAL
);
CREATE TABLE IF NOT EXISTS models (
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, provider TEXT NOT NULL, base_url TEXT NOT NULL,
  model TEXT NOT NULL, api_key_enc TEXT DEFAULT '', temperature REAL DEFAULT 0,
  timeout_seconds INTEGER DEFAULT 180, disable_thinking INTEGER DEFAULT 1,
  is_default INTEGER DEFAULT 0, updated_at REAL
);
CREATE TABLE IF NOT EXISTS databases (
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, db_type TEXT NOT NULL, host TEXT DEFAULT '',
  port INTEGER DEFAULT 0, database TEXT DEFAULT '', username TEXT DEFAULT '', password_enc TEXT DEFAULT '',
  options_json TEXT DEFAULT '{}', schemas TEXT DEFAULT '', include_tables TEXT DEFAULT '',
  exclude_tables TEXT DEFAULT '', blocked_tables TEXT DEFAULT '', notes TEXT DEFAULT '',
  examples TEXT DEFAULT '', is_default INTEGER DEFAULT 0, updated_at REAL,
  profile_values INTEGER DEFAULT 1, never_sample TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY, ts REAL, username TEXT, source TEXT, db_name TEXT, model_name TEXT,
  question TEXT, sql TEXT, status TEXT, rows INTEGER, duration_ms INTEGER, error TEXT, attempts INTEGER
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
"""


def _private_file(path: Path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(content)


def _split(text: str) -> list[str]:
    return [v.strip() for v in (text or "").replace("\n", ",").split(",") if v.strip()]


class Store:
    def __init__(self, data_dir: str | os.PathLike):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass
        key_path = self.data_dir / "secret.key"
        if not key_path.exists():
            _private_file(key_path, Fernet.generate_key())
        mode = stat.S_IMODE(key_path.stat().st_mode)
        if mode & 0o077:
            os.chmod(key_path, 0o600)
        self._fernet = Fernet(key_path.read_bytes().strip())
        self.db_path = self.data_dir / "chanakya.db"
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(SCHEMA_SQL)
            cols = {r[1] for r in c.execute("PRAGMA table_info(databases)")}
            if "profile_values" not in cols:   # upgrade from 1.0
                c.execute("ALTER TABLE databases ADD COLUMN profile_values INTEGER DEFAULT 1")
            if "never_sample" not in cols:
                c.execute("ALTER TABLE databases ADD COLUMN never_sample TEXT DEFAULT ''")
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    # --------------------------------------------------------------- basics
    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def encrypt(self, text: str) -> str:
        return self._fernet.encrypt(text.encode("utf-8")).decode("ascii") if text else ""

    def decrypt(self, token: str) -> str:
        if not token:
            return ""
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken as e:
            raise RuntimeError("A saved password cannot be decrypted. Was data/secret.key replaced? "
                               "Enter the password again in the portal.") from e

    def session_secret(self) -> bytes:
        p = self.data_dir / "session.key"
        if not p.exists():
            _private_file(p, os.urandom(32).hex().encode())
        return p.read_bytes().strip()

    # ---------------------------------------------------------------- users
    def user_count(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT count(*) FROM users").fetchone()[0]

    def create_user(self, username: str, password: str, role: str = "user"):
        username = username.strip()
        if not username or len(password) < 8:
            raise ValueError("Username is required and the password needs at least 8 characters.")
        if role not in ("admin", "user"):
            raise ValueError("Role must be admin or user.")
        with self._conn() as c:
            c.execute("INSERT INTO users(username, password_hash, role, created_at) VALUES(?,?,?,?)",
                      (username, generate_password_hash(password), role, time.time()))

    def set_password(self, username: str, password: str):
        if len(password) < 8:
            raise ValueError("The password needs at least 8 characters.")
        with self._conn() as c:
            n = c.execute("UPDATE users SET password_hash=? WHERE username=?",
                          (generate_password_hash(password), username)).rowcount
        if not n:
            raise ValueError(f"No user named {username}.")

    def check_login(self, username: str, password: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM users WHERE username=?", (username.strip(),)).fetchone()
            if row and check_password_hash(row["password_hash"], password):
                c.execute("UPDATE users SET last_login=? WHERE id=?", (time.time(), row["id"]))
                return dict(row)
        # same work for unknown users, so timing does not reveal which usernames exist
        check_password_hash(generate_password_hash("x"), password)
        return None

    def get_user(self, user_id: int) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT id, username, role, created_at, last_login FROM users WHERE id=?",
                            (user_id,)).fetchone()
            return dict(row) if row else None

    def list_users(self) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT id, username, role, created_at, last_login FROM users ORDER BY username")]

    def delete_user(self, user_id: int):
        with self._conn() as c:
            admins = c.execute("SELECT count(*) FROM users WHERE role='admin'").fetchone()[0]
            row = c.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
            if row and row["role"] == "admin" and admins <= 1:
                raise ValueError("You cannot delete the last admin.")
            c.execute("DELETE FROM users WHERE id=?", (user_id,))

    # ------------------------------------------------------------- settings
    def settings(self) -> dict:
        out = dict(DEFAULT_SETTINGS)
        with self._conn() as c:
            out.update({r["key"]: r["value"] for r in c.execute("SELECT key, value FROM settings")})
        return out

    def setting_int(self, key: str) -> int:
        return int(self.settings()[key])

    def save_settings(self, values: dict):
        with self._conn() as c:
            for k, v in values.items():
                if k in DEFAULT_SETTINGS:
                    c.execute("INSERT INTO settings(key, value) VALUES(?,?) "
                              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))

    # --------------------------------------------------------------- models
    def list_models(self) -> list[dict]:
        with self._conn() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM models ORDER BY is_default DESC, name")]
        for r in rows:
            r["has_api_key"] = bool(r.pop("api_key_enc"))
        return rows

    def get_model(self, model_id: int | None = None) -> dict | None:
        with self._conn() as c:
            if model_id:
                row = c.execute("SELECT * FROM models WHERE id=?", (model_id,)).fetchone()
            else:
                row = c.execute("SELECT * FROM models ORDER BY is_default DESC, id LIMIT 1").fetchone()
            return dict(row) if row else None

    def save_model(self, data: dict, model_id: int | None = None) -> int:
        fields = {
            "name": data["name"].strip(), "provider": data["provider"], "base_url": data["base_url"].strip(),
            "model": data["model"].strip(), "temperature": float(data.get("temperature") or 0),
            "timeout_seconds": int(data.get("timeout_seconds") or 180),
            "disable_thinking": 1 if data.get("disable_thinking") else 0, "updated_at": time.time(),
        }
        if fields["provider"] not in ("ollama", "openai"):
            raise ValueError("Unknown model server type.")
        if not fields["name"] or not fields["base_url"] or not fields["model"]:
            raise ValueError("Name, server URL and model are required.")
        if not fields["base_url"].startswith(("http://", "https://")):
            raise ValueError("The server URL must start with http:// or https://")
        if data.get("api_key"):
            fields["api_key_enc"] = self.encrypt(data["api_key"])
        elif data.get("clear_api_key"):
            fields["api_key_enc"] = ""
        with self._conn() as c:
            if model_id:
                sets = ", ".join(f"{k}=?" for k in fields)
                c.execute(f"UPDATE models SET {sets} WHERE id=?", (*fields.values(), model_id))
            else:
                cols = ", ".join(fields)
                c.execute(f"INSERT INTO models({cols}) VALUES({', '.join('?' * len(fields))})",
                          tuple(fields.values()))
                model_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            if data.get("is_default") or c.execute("SELECT count(*) FROM models").fetchone()[0] == 1:
                c.execute("UPDATE models SET is_default = (id = ?)", (model_id,))
        return model_id

    def delete_model(self, model_id: int):
        with self._conn() as c:
            c.execute("DELETE FROM models WHERE id=?", (model_id,))

    def llm_config(self, row: dict) -> LLMConfig:
        return LLMConfig(provider=row["provider"], base_url=row["base_url"], model=row["model"],
                         api_key=self.decrypt(row.get("api_key_enc") or ""),
                         temperature=float(row.get("temperature") or 0),
                         timeout_seconds=int(row.get("timeout_seconds") or 180),
                         disable_thinking=bool(row.get("disable_thinking")))

    # ------------------------------------------------------------ databases
    def list_databases(self) -> list[dict]:
        with self._conn() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM databases ORDER BY is_default DESC, name")]
        for r in rows:
            r["has_password"] = bool(r.pop("password_enc"))
        return rows

    def get_database(self, db_id: int | None = None) -> dict | None:
        with self._conn() as c:
            if db_id:
                row = c.execute("SELECT * FROM databases WHERE id=?", (db_id,)).fetchone()
            else:
                row = c.execute("SELECT * FROM databases ORDER BY is_default DESC, id LIMIT 1").fetchone()
            return dict(row) if row else None

    def save_database(self, data: dict, db_id: int | None = None) -> int:
        from .executor import DB_TYPES
        options = data.get("options") or {}
        if isinstance(options, str):
            options = _parse_options(options)
        fields = {
            "name": data["name"].strip(), "db_type": data["db_type"], "host": (data.get("host") or "").strip(),
            "port": int(data.get("port") or 0), "database": (data.get("database") or "").strip(),
            "username": (data.get("username") or "").strip(), "options_json": json.dumps(options),
            "schemas": data.get("schemas", ""), "include_tables": data.get("include_tables", ""),
            "exclude_tables": data.get("exclude_tables", ""), "blocked_tables": data.get("blocked_tables", ""),
            "notes": data.get("notes", ""), "examples": data.get("examples", ""), "updated_at": time.time(),
            "profile_values": 1 if data.get("profile_values") else 0, "never_sample": data.get("never_sample", ""),
        }
        if fields["db_type"] not in DB_TYPES:
            raise ValueError("Unknown database type.")
        if not fields["name"]:
            raise ValueError("A name is required.")
        if fields["db_type"] == "sqlite":
            if not fields["database"]:
                raise ValueError("Enter the full path of the SQLite file.")
        elif not fields["host"]:
            raise ValueError("The server address (host) is required.")
        if data.get("password"):
            fields["password_enc"] = self.encrypt(data["password"])
        elif data.get("clear_password"):
            fields["password_enc"] = ""
        with self._conn() as c:
            if db_id:
                sets = ", ".join(f"{k}=?" for k in fields)
                c.execute(f"UPDATE databases SET {sets} WHERE id=?", (*fields.values(), db_id))
            else:
                cols = ", ".join(fields)
                c.execute(f"INSERT INTO databases({cols}) VALUES({', '.join('?' * len(fields))})",
                          tuple(fields.values()))
                db_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            if data.get("is_default") or c.execute("SELECT count(*) FROM databases").fetchone()[0] == 1:
                c.execute("UPDATE databases SET is_default = (id = ?)", (db_id,))
        return db_id

    def update_database_text(self, db_id: int, field: str, value: str):
        if field not in ("notes", "examples"):
            raise ValueError("bad field")
        with self._conn() as c:
            c.execute(f"UPDATE databases SET {field}=?, updated_at=? WHERE id=?", (value, time.time(), db_id))

    def delete_database(self, db_id: int):
        with self._conn() as c:
            c.execute("DELETE FROM databases WHERE id=?", (db_id,))

    def db_settings(self, row: dict) -> DBSettings:
        return DBSettings(db_type=row["db_type"], host=row["host"], port=int(row["port"] or 0),
                          database=row["database"], username=row["username"],
                          password=self.decrypt(row.get("password_enc") or ""),
                          options=json.loads(row.get("options_json") or "{}"),
                          key=f"db{row['id']}:{row['updated_at']}")

    @staticmethod
    def db_lists(row: dict) -> dict:
        return {k: _split(row.get(k, "")) for k in ("schemas", "include_tables", "exclude_tables", "blocked_tables",
                                                   "never_sample")}

    # ---------------------------------------------------------------- audit
    def audit(self, **entry):
        cols = ("ts", "username", "source", "db_name", "model_name", "question", "sql", "status",
                "rows", "duration_ms", "error", "attempts")
        entry.setdefault("ts", time.time())
        with self._conn() as c:
            c.execute(f"INSERT INTO audit({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                      tuple(entry.get(k) for k in cols))
        # also append to a plain log file for log shipping (e.g. to your SIEM)
        line = json.dumps({k: entry.get(k) for k in cols}, ensure_ascii=False, default=str)
        with self._lock:
            log = self.data_dir / "audit.jsonl"
            new = not log.exists()
            with open(log, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            if new:
                os.chmod(log, 0o600)

    def audit_entries(self, limit: int = 200, username: str | None = None) -> list[dict]:
        with self._conn() as c:
            if username:
                rows = c.execute("SELECT * FROM audit WHERE username=? ORDER BY id DESC LIMIT ?", (username, limit))
            else:
                rows = c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]


def _parse_options(text: str) -> dict:
    """'key=value' per line (or separated by &) -> dict."""
    out = {}
    for part in text.replace("&", "\n").splitlines():
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out
