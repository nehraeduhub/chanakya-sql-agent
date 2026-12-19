"""Health report for repairs. The redacted form is safe to show to an outside helper such as
Claude Code: it has no passwords, keys, usernames, addresses, questions or data values.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import os
import platform
import re
import sys
from urllib.parse import urlparse

from . import __version__
from .executor import DB_TYPES, Executor
from .llm import LLMClient, LLMError
from .netguard import check_host, check_url
from .store import Store

_QUOTED = re.compile(r"('([^']|'')*'|\"[^\"]*\")")
_IPV4 = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")
_URL = re.compile(r"https?://[^\s'\"]+")


def scrub(text: str) -> str:
    """Remove values that could be data or addresses from an error message."""
    text = _URL.sub("<url>", text or "")
    text = _QUOTED.sub("'…'", text)
    text = _IPV4.sub("<ip>", text)
    return text[:400]


def _host_kind(host: str) -> str:
    if not host:
        return "none"
    try:
        ip = ipaddress.ip_address(host)
        return "this server" if ip.is_loopback else "private address" if ip.is_private else "other address"
    except ValueError:
        return "this server" if host in ("localhost",) else "host name"


def build_report(store: Store, redact: bool = True, check_connections: bool = True) -> str:
    s = store.settings()
    lines = [
        "# Chanakya health report",
        f"- Created: {dt.datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"- Chanakya {__version__}, Python {platform.python_version()}, {platform.platform()}",
        f"- Redacted: {'yes (no passwords, users, addresses, questions or data)' if redact else 'NO - keep on this server'}",
        "",
        "## Settings",
    ]
    for k in sorted(s):
        lines.append(f"- {k} = {s[k]}")
    env = {k: os.environ.get(k, "") for k in ("CHANAKYA_HTTPS", "CHANAKYA_BIND", "CHANAKYA_PORT", "CHANAKYA_ALLOW_NETWORKS")}
    lines.append("- service: " + ", ".join(f"{k}={v or '-'}" for k, v in env.items()))
    users = store.list_users()
    lines += ["", "## Users", f"- {len(users)} users, {sum(u['role'] == 'admin' for u in users)} admins"]
    if not redact:
        lines += [f"  - {u['username']} ({u['role']})" for u in users]

    lines += ["", "## Models"]
    for m in store.list_models():
        row = store.get_model(m["id"])
        host = urlparse(row["base_url"]).hostname or ""
        where = _host_kind(host) if redact else row["base_url"]
        status = ""
        if check_connections:
            try:
                ok, why = check_url(row["base_url"])
                LLMClient(store.llm_config(row)).list_models()
                status = "server reachable" + ("" if ok else f"; offline lock would refuse it ({scrub(why) if redact else why})")
            except (LLMError, RuntimeError) as e:
                status = "FAILED: " + (scrub(str(e)) if redact else str(e))
        lines.append(f"- model #{m['id']}: {row['provider']} at {where}, model {row['model']}"
                     f"{' (default)' if row['is_default'] else ''}: {status}")

    lines += ["", "## Databases"]
    ex = Executor()
    for d in store.list_databases():
        row = store.get_database(d["id"])
        kind = DB_TYPES.get(row["db_type"], ("?",))[0]
        where = ("file" if row["db_type"] == "sqlite" else _host_kind(row["host"])) if redact else \
            (row["database"] if row["db_type"] == "sqlite" else f"{row['username']}@{row['host']}:{row['port']}/{row['database']}")
        status = ""
        if check_connections:
            try:
                st = store.db_settings(row)
                ex.test_connection(st)
                can_write, rights = ex.write_access_check(st)
                status = "connected; " + rights
                if row["db_type"] != "sqlite" and not check_host(row["host"])[0]:
                    status += "; offline lock would refuse its address"
            except Exception as e:  # noqa: BLE001
                msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
                status = f"FAILED ({type(e).__name__}): " + (scrub(msg) if redact else msg)
        lines.append(f"- database #{d['id']}: {kind} at {where}, code learning "
                     f"{'on' if row.get('profile_values', 1) else 'off'}, {len((row.get('notes') or '').splitlines())} note lines, "
                     f"{(row.get('examples') or '').count('Q:')} examples: {status}")

    entries = store.audit_entries(500)
    by_status: dict[str, int] = {}
    for e in entries:
        by_status[e["status"]] = by_status.get(e["status"], 0) + 1
    lines += ["", "## Last 500 questions", "- " + (", ".join(f"{k}: {v}" for k, v in sorted(by_status.items())) or "none")]
    problems = [e for e in entries if e["status"] not in ("ok", "export")][:20]
    if problems:
        lines += ["", "## Recent problems (newest first)"]
        for e in problems:
            when = dt.datetime.fromtimestamp(e["ts"]).isoformat(timespec="minutes")
            err = scrub(e["error"] or "") if redact else (e["error"] or "")
            lines.append(f"- {when} {e['status']} after {e['attempts']} tries: {err}")
            if not redact:
                lines.append(f"  question: {e['question']}\n  sql: {e['sql']}")
    lines += ["", f"(Python executable: {sys.executable})" if not redact else ""]
    return "\n".join(lines).rstrip() + "\n"
