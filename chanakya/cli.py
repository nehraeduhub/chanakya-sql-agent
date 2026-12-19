"""Command line: user management, checks, and asking questions from the terminal.

    chanakya-admin create-user admin --role admin
    chanakya-admin set-password admin
    chanakya-admin users
    chanakya-admin check
    chanakya-admin ask "how many personnel are in each unit?" [--db NAME] [--csv out.csv]
    chanakya-admin serve [--host 127.0.0.1 --port 8085]      (test server; use gunicorn in production)
    chanakya-admin doctor [--full] [--no-check]               (health report; redacted unless --full)
    chanakya-admin repair-mode on|off|status                  (pause chat for users during a repair)
"""

from __future__ import annotations

import argparse
import csv
import getpass
import os
import sys
from pathlib import Path

from .store import Store


def _store(args) -> Store:
    return Store(args.data_dir or os.environ.get("CHANAKYA_DATA_DIR") or Path.cwd() / "data")


def _password(prompt="Password: ") -> str:
    p1 = getpass.getpass(prompt)
    p2 = getpass.getpass("Repeat password: ")
    if p1 != p2:
        raise SystemExit("The passwords do not match.")
    return p1


def format_table(columns: list[str], rows: list[list], max_width: int = 40) -> str:
    def cell(v):
        s = "NULL" if v is None else str(v)
        s = s.replace("\n", " ")
        return s if len(s) <= max_width else s[: max_width - 1] + "…"
    data = [[cell(c) for c in columns]] + [[cell(v) for v in r] for r in rows]
    widths = [max(len(r[i]) for r in data) for i in range(len(columns))]
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    out = [sep, "| " + " | ".join(data[0][i].ljust(widths[i]) for i in range(len(columns))) + " |", sep]
    for r in data[1:]:
        out.append("| " + " | ".join(r[i].ljust(widths[i]) for i in range(len(columns))) + " |")
    out.append(sep)
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="chanakya-admin", description="Chanakya SQL Agent admin tool")
    ap.add_argument("--data-dir", help="data folder (default: $CHANAKYA_DATA_DIR or ./data)")
    sp = ap.add_subparsers(dest="cmd", required=True)
    c = sp.add_parser("create-user", help="add a user")
    c.add_argument("username")
    c.add_argument("--role", choices=["admin", "user"], default="user")
    c.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
    s = sp.add_parser("set-password", help="change a user's password")
    s.add_argument("username")
    s.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
    sp.add_parser("users", help="list users")
    sp.add_parser("check", help="test the default model and every database")
    a = sp.add_parser("ask", help="ask a question from the terminal")
    a.add_argument("question")
    a.add_argument("--db", help="database name (default: the default database)")
    a.add_argument("--model", help="model name (default: the default model)")
    a.add_argument("--csv", help="also save the result to this CSV file")
    dr = sp.add_parser("doctor", help="print a health report (redacted, safe to share for repairs)")
    dr.add_argument("--full", action="store_true", help="include users, addresses and recent questions (keep private)")
    dr.add_argument("--no-check", action="store_true", help="do not test the model and database connections")
    rm = sp.add_parser("repair-mode", help="pause chat for users while an admin repairs Chanakya")
    rm.add_argument("state", choices=["on", "off", "status"])
    v = sp.add_parser("serve", help="run a test web server")
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--port", type=int, default=8085)
    args = ap.parse_args(argv)

    if args.cmd == "serve":
        from .web import create_app
        os.environ.setdefault("CHANAKYA_DATA_DIR", str(args.data_dir or Path.cwd() / "data"))
        create_app().run(host=args.host, port=args.port, threaded=True)
        return 0

    store = _store(args)
    if args.cmd == "create-user":
        pw = sys.stdin.readline().rstrip("\r\n") if args.password_stdin else _password()
        store.create_user(args.username, pw, args.role)
        print(f"User {args.username} ({args.role}) created.")
    elif args.cmd == "set-password":
        pw = sys.stdin.readline().rstrip("\r\n") if args.password_stdin else _password("New password: ")
        store.set_password(args.username, pw)
        print("Password changed.")
    elif args.cmd == "users":
        for u in store.list_users():
            print(f"{u['username']:<24} {u['role']}")
    elif args.cmd == "doctor":
        from .doctor import build_report
        print(build_report(store, redact=not args.full, check_connections=not args.no_check), end="")
    elif args.cmd == "repair-mode":
        if args.state != "status":
            store.save_settings({"maintenance_mode": 1 if args.state == "on" else 0})
            store.audit(username=os.environ.get("SUDO_USER") or os.environ.get("USER", "cli"), source="cli",
                        db_name="", model_name="", question="", sql="", status=f"repair_mode_{args.state}",
                        rows=None, duration_ms=0, error="", attempts=0)
        print("Repair mode is " + ("on" if store.settings()["maintenance_mode"] == "1" else "off") + ".")
    elif args.cmd == "check":
        return _check(store)
    elif args.cmd == "ask":
        return _ask(store, args)
    return 0


def _check(store: Store) -> int:
    from .executor import Executor
    from .llm import LLMClient, LLMError
    ok = True
    m = store.get_model()
    if not m:
        print("Model: none set up")
        ok = False
    else:
        try:
            print(f"Model {m['name']} ({m['model']}): {LLMClient(store.llm_config(m)).ping()[:60]!r}")
        except LLMError as e:
            print(f"Model {m['name']}: FAILED - {e}")
            ok = False
    ex = Executor()
    dbs = store.list_databases()
    if not dbs:
        print("Databases: none set up")
        ok = False
    for d in dbs:
        row = store.get_database(d["id"])
        s = store.db_settings(row)
        try:
            ex.test_connection(s)
            _, rights = ex.write_access_check(s)
            print(f"Database {d['name']}: connected. {rights}")
        except Exception as e:  # noqa: BLE001
            print(f"Database {d['name']}: FAILED - {str(e).splitlines()[0][:200]}")
            ok = False
    return 0 if ok else 1


def _ask(store: Store, args) -> int:
    from .agent import Agent, DatabaseProfile
    db_row = next((store.get_database(d["id"]) for d in store.list_databases()
                   if not args.db or d["name"].lower() == args.db.lower()), None)
    m_row = next((store.get_model(m["id"]) for m in store.list_models()
                  if not args.model or m["name"].lower() == args.model.lower()), None)
    if not db_row or not m_row:
        print("Set up a model and a database in the portal first (or check the names).", file=sys.stderr)
        return 2
    s = store.settings()
    from .agent import AgentOptions
    opts = AgentOptions(max_rows=int(s["max_rows"]), query_timeout_seconds=int(s["query_timeout_seconds"]),
                        max_retries=int(s["max_retries"]), add_row_limit=s["add_row_limit_to_sql"] == "1",
                        summarize_results=s["summarize_results"] == "1",
                        max_schema_chars=int(s["max_schema_chars"]),
                        max_tables_in_prompt=int(s["max_tables_in_prompt"]),
                        allow_cross_database=s["allow_cross_database"] == "1")
    prof = DatabaseProfile(name=db_row["name"], settings=store.db_settings(db_row), notes=db_row["notes"] or "",
                           examples=db_row["examples"] or "", **store.db_lists(db_row))

    def emit(ev):
        t = ev.get("type")
        if t == "step":
            print(f"⏺ {ev['text']}…", file=sys.stderr)
        elif t == "sql":
            print(f"\n{ev['sql']}\n", file=sys.stderr)
        elif t in ("blocked", "db_error", "error", "cannot_answer"):
            print(f"  ⎿ {ev['text']}", file=sys.stderr)

    res = Agent().ask(args.question, prof, store.llm_config(m_row), opts, emit=emit)
    store.audit(username=os.environ.get("USER", "cli"), source="cli", db_name=db_row["name"], model_name=m_row["name"],
                question=args.question, sql=res.sql, status=res.status,
                rows=len(res.result.rows) if res.result else None, duration_ms=res.duration_ms,
                error=res.error, attempts=res.attempts)
    if res.status != "ok":
        print(f"Not answered ({res.status}): {res.error}", file=sys.stderr)
        return 1
    r = res.result
    print(format_table(r.columns, r.rows))
    print(f"{len(r.rows)} rows{' (row limit reached)' if r.truncated else ''} · {res.duration_ms} ms")
    if res.answer:
        print(res.answer)
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(r.columns)
            w.writerows(r.rows)
        print(f"Saved {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
