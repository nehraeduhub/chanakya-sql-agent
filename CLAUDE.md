# Chanakya SQL Agent: rules for Claude Code repair sessions

Chanakya is an offline chat-to-SQL agent used inside a government network on lakhs of employee
records. It runs on Ubuntu as the `chanakya` systemd service. An admin opens Claude Code here only
to diagnose and fix problems. Treat the data as confidential.

## Hard rules
- Never read, copy, print or query employee data. Do not run SELECTs against the production
  database except `SELECT 1`-style connection checks, and only if the admin asks.
- Never open `/var/lib/chanakya` (secret.key, chanakya.db, audit.jsonl) or `/etc/chanakya/tls`.
  They hold encryption keys, saved passwords and the audit log. Do not ask for sudo to read them.
- Never print or log database passwords, API keys or session keys.
- Keep it offline: no CDN links, web fonts, telemetry, update checks or outbound calls in the app.
  The service is sandboxed with systemd `IPAddressDeny=any`; do not weaken that or the offline lock
  (`chanakya/netguard.py`).
- Do not weaken the read-only guard: `chanakya/validator.py` (single SELECT only), the read-only
  transaction in `chanakya/executor.py`, the row and time limits, and the audit log.
- Change code in this repository only. Install with `sudo ./install.sh`, which the admin runs.

## Where things are
- `chanakya/agent.py`: question -> schema -> model -> validate -> run -> retry -> explain.
- `chanakya/validator.py`: sqlglot-based SELECT-only checker. Add a failing test before changing it.
- `chanakya/executor.py`: connections, read-only execution, timeouts, CSV streaming.
- `chanakya/schema.py`, `chanakya/values.py`: structure reading and code-value learning (skips personal columns).
- `chanakya/llm.py`: Ollama and OpenAI-compatible clients (stdlib only).
- `chanakya/store.py`: portal storage, Fernet-encrypted secrets.
- `chanakya/web/`: Flask portal and chat (no outside JS or CSS; strict CSP).
- `chanakya/doctor.py`: the redacted health report in `.chanakya-report.md`.
- `install.sh`: Ubuntu installer and systemd unit.

## Checks
```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -e ".[all]" pyflakes
python -m pyflakes chanakya tests
python -m unittest discover -s tests -t .
```
`tests/fake_llm.py` stands in for the model. `tests/test_postgres.py` runs only with
`CHANAKYA_TEST_PG_URL` set, against the made-up data in `sample/make_pg_demo.sql`, never production.

## Common problems
- "Cannot reach the model server": Ollama stopped, or listens on another address/port.
- "Offline lock": the model or database address is public; the admin may add an internal range to
  `CHANAKYA_ALLOW_NETWORKS` in `/etc/chanakya/chanakya.env` and rerun `sudo ./install.sh`.
- Wrong SQL: improve the dialect rules in `agent.py` or suggest notes/examples to the admin; never
  loosen the validator to make a query pass.
