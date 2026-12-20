"""Learns the common values of short "code" columns (status, rank, unit, state...) so the
model can filter on them correctly, e.g. status = 'S' rather than status = 'Serving'.

Only low-variety text columns are read, from a sample of rows, and columns whose names look
personal (name, phone, Aadhaar, address, salary...) are always skipped. The values go only to
your local model. An admin can switch this off per database.
"""

from __future__ import annotations

import re
import time

from .executor import DBSettings, Executor, ExecutionError, dialect_of
from .schema import SchemaCatalog

MAX_VALUES = 30
SAMPLE_ROWS = 20000
TIME_BUDGET_S = 60
MAX_COLUMNS = 400

# Column-name parts that mean "personal or free text": never sampled.
SENSITIVE_PARTS = {
    "name", "fname", "lname", "surname", "father", "mother", "spouse", "phone", "mobile", "mob", "tel",
    "email", "mail", "aadhaar", "aadhar", "adhar", "uid", "pan", "passport", "address", "addr", "street",
    "dob", "birth", "password", "passwd", "pwd", "pass", "salary", "pay", "basic", "account", "acct",
    "ifsc", "bank", "remark", "remarks", "description", "desc", "comment", "comments", "note", "notes",
    "photo", "image", "img", "token", "secret", "otp", "pin", "ip", "mac", "disease", "diagnosis",
    "medical", "illness", "religion", "caste",
}
SENSITIVE_SUBSTRINGS = ("aadhaar", "aadhar", "password", "phone", "mobile", "email", "salary", "address",
                        "birth", "passport", "account", "disease", "diagnos", "religion", "caste")
TEXT_TYPE = re.compile(r"CHAR|TEXT|STRING|ENUM|NVARCHAR|VARCHAR|CLOB", re.I)


def _parts(name: str) -> set[str]:
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)
    return {p for p in re.split(r"[^a-z0-9]+", spaced.lower()) if p}


# "unit_name", "frontier_name", "rank_name" are names of things, not people.
ORG_WORDS = {
    "unit", "frontier", "sector", "rank", "state", "district", "branch", "wing", "dept", "department",
    "course", "institute", "type", "leave", "post", "designation", "battalion", "bn", "company", "coy",
    "office", "location", "city", "country", "status", "trade", "cadre", "section", "division", "zone",
    "region", "command", "group", "team", "project", "item", "product", "category", "grade", "level",
}


def is_sensitive(column: str, extra: list[str] | None = None) -> bool:
    low = column.lower()
    parts = _parts(column)
    hits = parts & SENSITIVE_PARTS
    if hits == {"name"} and parts & ORG_WORDS:
        hits = set()
    if hits or any(s in low for s in SENSITIVE_SUBSTRINGS):
        return True
    for pat in extra or []:
        p = pat.strip().lower()
        if p and (p == low or (p.endswith("*") and low.startswith(p[:-1])) or (p.startswith("*") and low.endswith(p[1:]))):
            return True
    return False


def _short_text(ctype: str) -> bool:
    if not TEXT_TYPE.search(ctype):
        return False
    m = re.search(r"\((\d+)\)", ctype)
    if m and int(m.group(1)) > 60:
        return False
    return "MAX" not in ctype.upper()


def _parse_pg_array(text: str) -> list[str]:
    """'{S,R,"Head Constable"}' -> ['S', 'R', 'Head Constable']"""
    text = (text or "").strip()
    if not (text.startswith("{") and text.endswith("}")):
        return []
    out, cur, quoted, i, body = [], "", False, 0, text[1:-1]
    while i < len(body):
        ch = body[i]
        if quoted:
            if ch == "\\" and i + 1 < len(body):
                cur += body[i + 1]
                i += 1
            elif ch == '"':
                quoted = False
            else:
                cur += ch
        elif ch == '"':
            quoted = True
        elif ch == ",":
            out.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    if body:
        out.append(cur)
    return [v for v in out if v != "NULL"]


def learn_values(executor: Executor, s: DBSettings, cat: SchemaCatalog, never_sample: list[str] | None = None,
                 timeout: int = 5) -> int:
    """Fill Column.values in place. Returns the number of columns that got values."""
    dialect = dialect_of(s)
    eng = executor.engine(s)
    q = eng.dialect.identifier_preparer.quote
    started, filled, tried = time.monotonic(), 0, 0

    pg_stats: dict[tuple[str, str], list[str]] = {}
    if dialect == "postgresql":
        try:
            r = executor.run(s, "SELECT schemaname, tablename, attname, n_distinct, most_common_vals::text "
                                "FROM pg_stats WHERE n_distinct > 0 AND n_distinct <= %d" % MAX_VALUES,
                             100000, 20)
            for sch, tbl, col, _nd, mcv in r.rows:
                vals = _parse_pg_array(mcv)
                if vals:
                    pg_stats[(f"{sch}.{tbl}".lower(), col.lower())] = vals
                    pg_stats.setdefault((tbl.lower(), col.lower()), vals)
        except ExecutionError:
            pass

    for t in cat.tables:
        for c in t.columns:
            if time.monotonic() - started > TIME_BUDGET_S or tried >= MAX_COLUMNS:
                return filled
            if c.primary_key or not _short_text(c.type) or is_sensitive(c.name, never_sample):
                continue
            key_full, key = (t.full_name.lower(), c.name.lower()), (t.name.lower(), c.name.lower())
            if dialect == "postgresql" and (key_full in pg_stats or key in pg_stats):
                vals = pg_stats.get(key_full) or pg_stats.get(key)
                c.values = [v for v in vals if len(v) <= 40][:MAX_VALUES]
                filled += bool(c.values)
                continue
            tried += 1
            table = ".".join(q(p) for p in (t.schema, t.name) if p)
            col = q(c.name)
            n = MAX_VALUES + 1
            if dialect == "mssql":
                sql = (f"SELECT TOP {n} v, COUNT(*) AS c FROM (SELECT TOP {SAMPLE_ROWS} {col} AS v FROM {table}) s "
                       f"WHERE v IS NOT NULL GROUP BY v ORDER BY c DESC")
            elif dialect == "oracle":
                sql = (f"SELECT v, COUNT(*) AS c FROM (SELECT {col} AS v FROM {table} FETCH FIRST {SAMPLE_ROWS} ROWS ONLY) s "
                       f"WHERE v IS NOT NULL GROUP BY v ORDER BY c DESC FETCH FIRST {n} ROWS ONLY")
            else:
                sql = (f"SELECT v, COUNT(*) AS c FROM (SELECT {col} AS v FROM {table} LIMIT {SAMPLE_ROWS}) s "
                       f"WHERE v IS NOT NULL GROUP BY v ORDER BY c DESC LIMIT {n}")
            try:
                r = executor.run(s, sql, n, timeout)
            except ExecutionError:
                continue
            vals = [str(row[0]) for row in r.rows if row[0] is not None]
            if 0 < len(vals) <= MAX_VALUES and all(len(v) <= 40 for v in vals):
                c.values = vals
                filled += 1
    return filled
