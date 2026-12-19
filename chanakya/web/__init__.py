"""Web portal and chat screen (Flask)."""

from __future__ import annotations

import json
import os
import queue
import secrets
import threading
import time
from collections import defaultdict
from functools import wraps
from pathlib import Path

from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template, request, session,
                   stream_with_context, url_for)

from .. import __version__
from ..agent import Agent, AgentOptions, DatabaseProfile, parse_examples
from ..executor import DB_TYPES, DBSettings, Executor
from ..doctor import build_report
from ..llm import LLMClient, LLMConfig, LLMError
from ..netguard import check_host, check_url, explain
from ..store import Store, _parse_options


def create_app(data_dir: str | os.PathLike | None = None) -> Flask:
    data_dir = Path(data_dir or os.environ.get("CHANAKYA_DATA_DIR") or Path.cwd() / "data")
    store = Store(data_dir)
    agent = Agent(Executor())

    app = Flask(__name__)
    app.secret_key = store.session_secret()
    https = os.environ.get("CHANAKYA_HTTPS", "0") == "1"
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_SECURE=https,
        SESSION_COOKIE_NAME="chanakya_session", PERMANENT_SESSION_LIFETIME=8 * 3600,
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    app.extensions["chanakya_store"] = store
    app.extensions["chanakya_agent"] = agent

    failed_logins: dict[str, list[float]] = defaultdict(list)

    # ------------------------------------------------------------ helpers
    def current_user():
        # cached per request (not in g, which a still-open streamed response could share)
        env = request.environ
        if "chanakya.user" not in env:
            uid = session.get("uid")
            env["chanakya.user"] = store.get_user(uid) if uid else None
        return env["chanakya.user"]

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    def check_csrf():
        sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Your session expired. Reload the page and try again.")

    def login_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not current_user():
                if request.path.startswith("/api/"):
                    return jsonify({"error": "Please sign in again."}), 401
                return redirect(url_for("login", next=request.path))
            if request.method == "POST":
                check_csrf()
            return fn(*a, **kw)
        return wrapper

    def admin_required(fn):
        @wraps(fn)
        @login_required
        def wrapper(*a, **kw):
            if current_user()["role"] != "admin":
                abort(403)
            return fn(*a, **kw)
        return wrapper

    def options() -> AgentOptions:
        s = store.settings()
        return AgentOptions(
            max_rows=int(s["max_rows"]), query_timeout_seconds=int(s["query_timeout_seconds"]),
            max_retries=int(s["max_retries"]), add_row_limit=s["add_row_limit_to_sql"] == "1",
            summarize_results=s["summarize_results"] == "1", summarize_max_rows=int(s["summarize_max_rows"]),
            max_schema_chars=int(s["max_schema_chars"]), max_tables_in_prompt=int(s["max_tables_in_prompt"]),
            allow_cross_database=s["allow_cross_database"] == "1", count_total=s["count_total"] == "1",
        )

    def profile(row: dict) -> DatabaseProfile:
        lists = store.db_lists(row)
        return DatabaseProfile(name=row["name"], settings=store.db_settings(row), notes=row.get("notes") or "",
                               examples=row.get("examples") or "",
                               profile_values=bool(row.get("profile_values", 1)), **lists)

    def offline_problem(model_row: dict | None, db_row: dict | None) -> str:
        """Offline lock: refuse a model or database outside this server / private network."""
        if store.settings()["offline_only"] != "1":
            return ""
        if model_row:
            ok, why = check_url(model_row["base_url"])
            if not ok:
                return explain("model server", why)
        if db_row and db_row["db_type"] != "sqlite":
            ok, why = check_host(db_row["host"])
            if not ok:
                return explain("database", why)
        return ""

    def maintenance_block():
        if store.settings()["maintenance_mode"] == "1" and current_user()["role"] != "admin":
            return jsonify({"error": "Chanakya is being repaired by an admin. Please try again a little later."}), 503
        return None

    def client_ip() -> str:
        return request.remote_addr or "?"

    @app.context_processor
    def inject():
        return {"user": current_user(), "csrf_token": csrf_token, "version": __version__, "DB_TYPES": DB_TYPES}

    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if request.path.startswith(("/api/", "/portal")):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    # --------------------------------------------------------------- auth
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if store.user_count() == 0:
            return render_template("no_users.html")
        error = ""
        if request.method == "POST":
            check_csrf()
            ip = client_ip()
            recent = [t for t in failed_logins[ip] if t > time.time() - 300]
            failed_logins[ip] = recent
            if len(recent) >= 5:
                error = "Too many failed sign-ins. Wait 5 minutes and try again."
            else:
                user = store.check_login(request.form.get("username", ""), request.form.get("password", ""))
                if user:
                    session.clear()
                    session.permanent = True
                    session["uid"] = user["id"]
                    failed_logins.pop(ip, None)
                    nxt = request.args.get("next", "/")
                    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
                failed_logins[ip].append(time.time())
                error = "Wrong username or password."
        return render_template("login.html", error=error)

    @app.post("/logout")
    @login_required
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # --------------------------------------------------------------- chat
    @app.get("/")
    @login_required
    def chat():
        dbs = [{"id": d["id"], "name": d["name"], "type": DB_TYPES[d["db_type"]][0], "default": d["is_default"]}
               for d in store.list_databases()]
        models = [{"id": m["id"], "name": m["name"], "model": m["model"], "default": m["is_default"]}
                  for m in store.list_models()]
        return render_template("chat.html", boot=({
            "dbs": dbs, "models": models, "is_admin": current_user()["role"] == "admin",
            "username": current_user()["username"], "max_rows": store.setting_int("max_rows"),
            "can_export": current_user()["role"] == "admin" or store.settings()["users_can_export"] == "1",
            "export_max_rows": store.setting_int("export_max_rows"),
            "maintenance": store.settings()["maintenance_mode"] == "1",
            "history_turns": store.setting_int("history_turns")}))

    def _pick(db_id, model_id):
        db_row = store.get_database(int(db_id) if db_id else None)
        model_row = store.get_model(int(model_id) if model_id else None)
        return db_row, model_row

    def _stream(work):
        """Run work(emit) in a thread and stream its events as NDJSON lines."""
        q: queue.Queue = queue.Queue()

        def runner():
            try:
                work(q.put)
            except Exception as e:  # noqa: BLE001
                q.put({"type": "error", "text": f"Unexpected error: {e}"})
                q.put({"type": "done", "status": "error"})
            finally:
                q.put(None)

        threading.Thread(target=runner, daemon=True).start()

        def gen():
            yield json.dumps({"type": "start"}) + "\n"
            while True:
                try:
                    ev = q.get(timeout=10)
                except queue.Empty:
                    yield json.dumps({"type": "ping"}) + "\n"
                    continue
                if ev is None:
                    break
                yield json.dumps(ev, ensure_ascii=False, default=str) + "\n"

        return Response(stream_with_context(gen()), mimetype="application/x-ndjson",
                        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})

    @app.post("/api/ask")
    @login_required
    def api_ask():
        body = request.get_json(silent=True) or {}
        question = str(body.get("question", "")).strip()[:2000]
        if not question:
            return jsonify({"error": "Type a question."}), 400
        blocked = maintenance_block()
        if blocked:
            return blocked
        db_row, model_row = _pick(body.get("db_id"), body.get("model_id"))
        if not db_row:
            return jsonify({"error": "No database is set up yet. An admin can add one under Databases."}), 400
        if not model_row:
            return jsonify({"error": "No model is set up yet. An admin can add one under Models."}), 400
        problem = offline_problem(model_row, db_row)
        if problem:
            return jsonify({"error": problem}), 400
        history = body.get("history") if isinstance(body.get("history"), list) else []
        history = history[-store.setting_int("history_turns"):] if store.setting_int("history_turns") else []
        username, client_ip_value = current_user()["username"], client_ip()
        opts = options()
        try:
            prof, llm_cfg = profile(db_row), store.llm_config(model_row)
        except RuntimeError as e:
            return jsonify({"error": str(e)}), 400

        def work(emit):
            res = agent.ask(question, prof, llm_cfg, opts, history=history, emit=emit)
            store.audit(username=username, source=f"web {client_ip_value}", db_name=db_row["name"],
                        model_name=model_row["name"], question=question, sql=res.sql, status=res.status,
                        rows=len(res.result.rows) if res.result else None, duration_ms=res.duration_ms,
                        error=res.error, attempts=res.attempts)

        return _stream(work)

    @app.post("/api/run")
    @login_required
    def api_run():
        body = request.get_json(silent=True) or {}
        sql = str(body.get("sql", "")).strip()[:20000]
        db_row, _ = _pick(body.get("db_id"), None)
        if not db_row or not sql:
            return jsonify({"error": "Choose a database and give the SQL to run."}), 400
        blocked = maintenance_block() or (offline_problem(None, db_row) and
                                          (jsonify({"error": offline_problem(None, db_row)}), 400))
        if blocked:
            return blocked
        username, ip, opts = current_user()["username"], client_ip(), options()
        try:
            prof = profile(db_row)
        except RuntimeError as e:
            return jsonify({"error": str(e)}), 400

        def work(emit):
            res = agent.run_sql(sql, prof, opts, emit=emit)
            store.audit(username=username, source=f"web {ip} (typed SQL)", db_name=db_row["name"],
                        model_name="", question="", sql=sql, status=res.status,
                        rows=len(res.result.rows) if res.result else None, duration_ms=res.duration_ms,
                        error=res.error, attempts=1)

        return _stream(work)

    @app.post("/api/export")
    @login_required
    def api_export():
        user = current_user()
        st = store.settings()
        if user["role"] != "admin" and st["users_can_export"] != "1":
            return jsonify({"error": "Only an admin can export full results."}), 403
        body = request.get_json(silent=True) or {}
        sql = str(body.get("sql", "")).strip()[:20000]
        db_row, _ = _pick(body.get("db_id"), None)
        if not db_row or not sql:
            return jsonify({"error": "Nothing to export."}), 400
        blocked = maintenance_block() or (offline_problem(None, db_row) and
                                          (jsonify({"error": offline_problem(None, db_row)}), 400))
        if blocked:
            return blocked
        try:
            prof = profile(db_row)
            cat = agent.catalog(prof)
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": f"Cannot read the structure: {str(e).splitlines()[0][:300]}"}), 400
        opts = options()
        opts.add_row_limit = False
        check = agent.validator(prof, opts, cat).validate(sql)
        if not check.ok:
            return jsonify({"error": check.reason}), 400
        cap, timeout = int(st["export_max_rows"]), int(st["export_timeout_seconds"])
        username, ip, t0 = user["username"], client_ip(), time.monotonic()

        def gen():
            import csv
            import io
            buf = io.StringIO()
            w = csv.writer(buf)
            n, status, err = 0, "export", ""
            buf.write("\ufeff")
            try:
                it = agent.executor.stream(prof.settings, check.sql, cap, timeout)
                w.writerow(next(it))
                for batch in it:
                    for r in batch:
                        w.writerow(["'" + v if isinstance(v, str) and v and v[0] in "=+-@\t\r" else v for v in r])
                    n += len(batch)
                    yield buf.getvalue()
                    buf.seek(0)
                    buf.truncate(0)
                yield buf.getvalue()
            except Exception as e:  # noqa: BLE001
                status, err = "export_error", str(e)[:300]
                yield f"\r\n# Export stopped: {err}\r\n"
            finally:
                store.audit(username=username, source=f"web {ip} (CSV export)", db_name=db_row["name"],
                            model_name="", question="(full export)", sql=check.sql, status=status, rows=n,
                            duration_ms=int((time.monotonic() - t0) * 1000), error=err, attempts=1)

        return Response(stream_with_context(gen()), mimetype="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="chanakya-export.csv"',
                                 "Cache-Control": "no-store", "X-Export-Limit": str(cap)})

    @app.get("/api/schema")
    @login_required
    def api_schema():
        db_row, _ = _pick(request.args.get("db_id"), None)
        if not db_row:
            return jsonify({"error": "No database is set up yet."}), 400
        try:
            cat = agent.catalog(profile(db_row), refresh=request.args.get("refresh") == "1")
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": f"Cannot read the structure: {str(e).splitlines()[0][:300]}"}), 400
        return jsonify({"name": db_row["name"], "tables": len(cat.tables), "text": cat.to_text()})

    @app.post("/api/examples")
    @admin_required
    def api_add_example():
        body = request.get_json(silent=True) or {}
        db_row, _ = _pick(body.get("db_id"), None)
        q, sql = str(body.get("question", "")).strip(), str(body.get("sql", "")).strip()
        if not db_row or not q or not sql:
            return jsonify({"error": "Nothing to save."}), 400
        text = (db_row.get("examples") or "").rstrip()
        block = f"Q: {q.replace(chr(10), ' ')}\nSQL: {sql}"
        store.update_database_text(db_row["id"], "examples", (text + "\n\n" if text else "") + block + "\n")
        return jsonify({"ok": True, "count": len(parse_examples(text + "\n\n" + block))})

    # ------------------------------------------------------------- portal
    @app.get("/portal")
    @admin_required
    def portal():
        return redirect(url_for("portal_models"))

    # models
    @app.get("/portal/models")
    @admin_required
    def portal_models():
        return render_template("models.html", models=store.list_models())

    @app.route("/portal/models/new", methods=["GET", "POST"])
    @app.route("/portal/models/<int:mid>", methods=["GET", "POST"])
    @admin_required
    def portal_model_form(mid=None):
        row = store.get_model(mid) if mid else None
        if mid and not row:
            abort(404)
        if request.method == "POST":
            if request.form.get("action") == "delete" and mid:
                store.delete_model(mid)
                flash("Model removed.")
                return redirect(url_for("portal_models"))
            try:
                if store.settings()["offline_only"] == "1":
                    ok, why = check_url(request.form.get("base_url", ""))
                    if not ok:
                        raise ValueError(explain("model server", why))
                store.save_model(request.form.to_dict(), mid)
                flash("Model saved.")
                return redirect(url_for("portal_models"))
            except (ValueError, KeyError) as e:
                flash(f"Not saved: {e}", "error")
                row = {**(row or {}), **request.form.to_dict()}
        return render_template("model_form.html", m=row or {}, mid=mid)

    def _llm_from_form(form: dict) -> LLMConfig:
        mid = form.get("id")
        saved = store.get_model(int(mid)) if mid else None
        key = form.get("api_key") or (store.decrypt(saved["api_key_enc"]) if saved and not form.get("clear_api_key") else "")
        return LLMConfig(provider=form.get("provider", "ollama"), base_url=form.get("base_url", "").strip(),
                         model=form.get("model", "").strip(), api_key=key,
                         timeout_seconds=min(int(form.get("timeout_seconds") or 60), 300),
                         disable_thinking=bool(form.get("disable_thinking")))

    @app.post("/portal/models/test")
    @admin_required
    def portal_model_test():
        cfg = _llm_from_form(request.form.to_dict())
        client = LLMClient(cfg)
        out = {"ok": False, "models": []}
        if store.settings()["offline_only"] == "1":
            ok, why = check_url(cfg.base_url)
            if not ok:
                out["message"] = explain("model server", why)
                return jsonify(out)
        try:
            out["models"] = client.list_models()
        except LLMError as e:
            out["message"] = str(e)
            return jsonify(out)
        if request.form.get("only_list") or not cfg.model:
            out["ok"] = True
            out["message"] = f"Server reached. {len(out['models'])} models found."
            return jsonify(out)
        try:
            t0 = time.monotonic()
            reply = client.ping()
            out["ok"] = True
            out["message"] = f"The model answered in {time.monotonic() - t0:.1f}s: {reply[:80]!r}"
        except LLMError as e:
            out["message"] = str(e)
        return jsonify(out)

    # databases
    @app.get("/portal/databases")
    @admin_required
    def portal_databases():
        return render_template("databases.html", dbs=store.list_databases())

    def _db_form_data(form: dict) -> dict:
        data = dict(form)
        if data.get("db_type") != "sqlite" and store.settings()["offline_only"] == "1" and data.get("host"):
            ok, why = check_host(data["host"])
            if not ok:
                raise ValueError(explain("database", why))
        if data.get("db_type") == "sqlite":
            p = Path(data.get("database", "")).expanduser()
            try:
                if p.resolve().is_relative_to(store.data_dir.resolve()):
                    raise ValueError("That file belongs to Chanakya itself and cannot be added as a database.")
            except OSError:
                pass
        return data

    @app.route("/portal/databases/new", methods=["GET", "POST"])
    @app.route("/portal/databases/<int:did>", methods=["GET", "POST"])
    @admin_required
    def portal_database_form(did=None):
        row = store.get_database(did) if did else None
        if did and not row:
            abort(404)
        if request.method == "POST":
            if request.form.get("action") == "delete" and did:
                store.delete_database(did)
                agent.executor.forget(f"db{did}:")
                flash("Database removed.")
                return redirect(url_for("portal_databases"))
            try:
                new_id = store.save_database(_db_form_data(request.form.to_dict()), did)
                agent.executor.forget(f"db{new_id}:")
                flash("Database saved. Use 'Test connection' to check it.")
                return redirect(url_for("portal_database_form", did=new_id))
            except (ValueError, KeyError) as e:
                flash(f"Not saved: {e}", "error")
                row = {**(row or {}), **request.form.to_dict()}
        options_text = ""
        if row:
            opts = row.get("options_json")
            opts = json.loads(opts) if isinstance(opts, str) and opts.startswith("{") else _parse_options(row.get("options", ""))
            options_text = "\n".join(f"{k}={v}" for k, v in opts.items())
        return render_template("database_form.html", d=row or {}, did=did, options_text=options_text,
                               n_examples=len(parse_examples((row or {}).get("examples", ""))))

    @app.post("/portal/databases/test")
    @admin_required
    def portal_database_test():
        form = request.form.to_dict()
        try:
            form = _db_form_data(form)
            did = form.get("id")
            saved = store.get_database(int(did)) if did else None
            pwd = form.get("password") or (store.decrypt(saved["password_enc"]) if saved and not form.get("clear_password") else "")
            s = DBSettings(db_type=form["db_type"], host=form.get("host", "").strip(), port=int(form.get("port") or 0),
                           database=form.get("database", "").strip(), username=form.get("username", "").strip(),
                           password=pwd, options=_parse_options(form.get("options", "")),
                           key=f"test:{secrets.token_hex(4)}")
        except (ValueError, KeyError, RuntimeError) as e:
            return jsonify({"ok": False, "message": str(e)})
        ex = agent.executor
        try:
            ex.test_connection(s)
            can_write, rights = ex.write_access_check(s)
            from ..schema import SchemaCatalog
            lists = {k: [v.strip() for v in form.get(k, "").replace("\n", ",").split(",") if v.strip()]
                     for k in ("schemas", "include_tables", "exclude_tables", "blocked_tables")}
            cat = SchemaCatalog.from_engine(ex.engine(s), schemas=lists["schemas"] or None,  # structure only
                                            include=lists["include_tables"] or None,
                                            exclude=lists["exclude_tables"] + lists["blocked_tables"])
            return jsonify({"ok": True, "message": f"Connected. {len(cat.tables)} tables and views visible.",
                            "rights": rights, "can_write": can_write,
                            "tables": [t.full_name for t in cat.tables][:300]})
        except Exception as e:  # noqa: BLE001
            msg = str(e).strip().splitlines()[0][:400] if str(e).strip() else type(e).__name__
            return jsonify({"ok": False, "message": f"Could not connect: {msg}"})
        finally:
            ex.forget(s.key)

    # settings
    @app.route("/portal/settings", methods=["GET", "POST"])
    @admin_required
    def portal_settings():
        if request.method == "POST":
            vals = {}
            try:
                for k in ("max_rows", "query_timeout_seconds", "max_retries", "summarize_max_rows",
                          "max_schema_chars", "max_tables_in_prompt", "history_turns",
                          "export_max_rows", "export_timeout_seconds"):
                    v = int(request.form.get(k, "0"))
                    if v < 0 or (k in ("max_rows", "query_timeout_seconds", "max_schema_chars") and v < 1):
                        raise ValueError(k)
                    vals[k] = v
                vals["max_rows"] = min(vals["max_rows"], 100000)
                vals["max_retries"] = min(vals["max_retries"], 3)
                vals["export_max_rows"] = min(vals["export_max_rows"], 5000000)
                for k in ("add_row_limit_to_sql", "summarize_results", "allow_cross_database", "count_total",
                          "users_can_export", "offline_only"):
                    vals[k] = 1 if request.form.get(k) else 0
                store.save_settings(vals)
                flash("Settings saved.")
            except ValueError as e:
                flash(f"Not saved: check the value of {e}", "error")
            return redirect(url_for("portal_settings"))
        return render_template("settings.html", s=store.settings())

    # users
    @app.route("/portal/users", methods=["GET", "POST"])
    @admin_required
    def portal_users():
        if request.method == "POST":
            action = request.form.get("action")
            try:
                if action == "add":
                    store.create_user(request.form.get("username", ""), request.form.get("password", ""),
                                      request.form.get("role", "user"))
                    flash("User added.")
                elif action == "password":
                    store.set_password(request.form.get("username", ""), request.form.get("password", ""))
                    flash("Password changed.")
                elif action == "delete":
                    uid = int(request.form.get("id", "0"))
                    if uid == current_user()["id"]:
                        raise ValueError("You cannot delete your own account.")
                    store.delete_user(uid)
                    flash("User removed.")
            except Exception as e:  # noqa: BLE001
                flash(f"Not done: {e}", "error")
            return redirect(url_for("portal_users"))
        return render_template("users.html", users=store.list_users())

    # audit
    @app.get("/portal/audit")
    @admin_required
    def portal_audit():
        return render_template("audit.html", entries=store.audit_entries(300))

    @app.route("/portal/maintenance", methods=["GET", "POST"])
    @admin_required
    def portal_maintenance():
        if request.method == "POST":
            on = request.form.get("action") == "on"
            store.save_settings({"maintenance_mode": 1 if on else 0})
            store.audit(username=current_user()["username"], source=f"web {client_ip()}", db_name="", model_name="",
                        question="", sql="", status="repair_mode_on" if on else "repair_mode_off", rows=None,
                        duration_ms=0, error="", attempts=0)
            flash("Repair mode is on: chat is paused for users, admins can still use it." if on
                  else "Repair mode is off: chat is open for everyone.")
            return redirect(url_for("portal_maintenance"))
        report = build_report(store, redact=True, check_connections=request.args.get("check") == "1")
        return render_template("maintenance.html", report=report, s=store.settings(),
                               checked=request.args.get("check") == "1")

    @app.get("/portal/maintenance/report.md")
    @admin_required
    def portal_maintenance_report():
        report = build_report(store, redact=True, check_connections=True)
        return Response(report, mimetype="text/markdown",
                        headers={"Content-Disposition": 'attachment; filename="chanakya-health-report.md"'})

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "version": __version__}

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def err(e):
        if request.path.startswith("/api/"):
            return jsonify({"error": getattr(e, "description", str(e))}), e.code
        return render_template("error.html", e=e), e.code

    return app
