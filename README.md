# ✻ Sutra AI

Ask your database questions in plain English or Hindi. Sutra AI sends the question and the
database structure to **your own local model** (Qwen on Ollama, or any OpenAI-compatible server),
checks that the SQL it writes is a single read-only `SELECT`, runs it, shows the result and then
**explains it in plain words**. It runs completely in-house: nothing goes online.

```
> how many leave applications are pending in each unit?
⏺ Reading the structure of HR database
  ⎿ 42 tables and views found, 6 sent to the model
⏺ Writing SQL
    SELECT u.unit_name, COUNT(*) AS pending FROM leave_applications l
    JOIN personnel p ON p.irla_no = l.irla_no JOIN units u ON u.unit_id = p.unit_id
    WHERE l.status = 'P' GROUP BY u.unit_name ORDER BY pending DESC
⏺ Running the query (read-only)
⏺ Result
  ┌─────────────────┬─────────┐
  │ unit_name       │ pending │ ...
  ⎿ 6 rows · 41 ms        [Copy SQL] [Download CSV] [Save as example]
⏺ 1,284 leave applications are pending across 6 units. 112 Battalion has the most, 318
  (25%), and Training Centre 3 has the fewest, 64.
```

**What you get**

- **Descriptive answers**: after every result, your local model writes 2 to 4 plain sentences:
  the direct answer first, then what stands out (highest, lowest, shares). Totals and percentages are
  worked out by the code and handed to the model, so it explains rather than guesses numbers.
- **Completely in-house**: an offline lock refuses any model server or database outside this server
  and your private network, and systemd blocks the service from every other address at kernel level.
  No CDN, web fonts, telemetry or update checks.
- **Admin-only repair with Claude Code**: a Repair page and `./repair-with-claude.sh` let an admin
  pause chat, open a short Claude Code session with a redacted health report, install the fix and
  close the session again.

- **Chat screen** in the style of Claude Code: dark terminal look, live steps, highlighted SQL,
  result tables, CSV download, follow-up questions ("now only the North sector"), `/` commands.
- **Admin portal**: add your model server and databases by URL, username and password, test
  them with one click, choose which tables the agent may see, and teach it with notes and examples.
- **Built for big databases** (tested on 2 lakh employees in PostgreSQL): learns the codes your
  columns use (status `S`/`R`, rank `CT`/`HC`...) so filters are right, shows the total number of
  matching rows when a list hits the row limit, exports every row to CSV (up to 3 lakh by default),
  and draws a bar chart for count-by-group answers.
- **Sharp PostgreSQL and SQL Server rules**: `ILIKE`, `date_trunc`, `FILTER` on PostgreSQL;
  `TOP`, `N'...'` for Hindi text, `DATEDIFF` and the ORDER BY-in-subquery rule on SQL Server.
- **Safety in layers**: SELECT-only checker, read-only transaction, row limit, time limit,
  blocked tables and functions, audit log of every question, login with roles.
- **Databases**: PostgreSQL, MySQL, MariaDB, SQL Server, Oracle, SQLite.
- **Models**: Ollama (`/api/chat`) or any OpenAI-compatible server (vLLM, LM Studio, llama.cpp, LocalAI).

---

## 1. Install on Ubuntu (one command)

On the Ubuntu server where your local model runs (22.04, 24.04 or later):

```bash
git clone https://github.com/nehraeduhub/chanakya-sql-agent.git && cd chanakya-sql-agent && sudo ./install.sh
```

The installer asks four things: the port (default 8085), whether other computers on your network
may open the portal, whether to use HTTPS (recommended), and the admin username and password.
It then:

- installs Python packages into `/opt/sutra/venv` (database drivers included),
- creates a `sutra` system account and the data folder `/var/lib/sutra` (readable only by it),
- creates a self-signed HTTPS certificate,
- sets up and starts the `sutra` systemd service (with systemd sandboxing),
- creates your admin account and tells you which Ollama models it found.

When it finishes it prints the address, for example `https://10.0.0.5:8085`. Your browser warns
once about the self-signed certificate; accept it for this server.

> If the ufw firewall is on and other computers should reach the portal: `sudo ufw allow 8085/tcp`

**Upgrade later:** `cd chanakya-sql-agent && git pull && sudo ./install.sh` (data and settings are kept).
Sutra AI was first called Chanakya. If an earlier Chanakya install is on the server, the installer
moves its users, connections, keys and audit log across to Sutra AI and removes the old service.
**Remove:** `sudo ./uninstall.sh` (keeps data) or `sudo ./uninstall.sh --purge` (deletes everything).

## 2. First setup in the portal

1. **Sign in** with the admin account.
2. **Models → Add model.** Server type *Ollama*, URL `http://127.0.0.1:11434`. Click **List models**,
   pick your Qwen model (for example `qwen2.5-coder:7b`), then **Test model** and **Save**.
   - vLLM: type *OpenAI-compatible*, URL `http://127.0.0.1:8000/v1`. LM Studio: `http://127.0.0.1:1234/v1`.
   - Qwen3 models: keep *Skip thinking mode* ticked for faster answers.
3. **Databases → Add database.** Choose the type, enter host, port, database name, the read-only
   username and its password. Click **Test connection**: it shows the tables it can see and warns
   you if the login can change data. Then **Save**.
4. Open **Chat** and ask.

Passwords and API keys are encrypted (Fernet/AES) with a key in `/var/lib/sutra/secret.key`,
which only the service account can read. Portal user passwords are stored as salted hashes.

## 3. Use a read-only database login (important)

The agent refuses anything that is not a single `SELECT`, but the database login should also be
read-only. Ideally give it only the tables or views it needs.

```sql
-- PostgreSQL
CREATE ROLE sutra_ro LOGIN PASSWORD 'choose-a-strong-one';
GRANT CONNECT ON DATABASE hrdb TO sutra_ro;
GRANT USAGE ON SCHEMA public TO sutra_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO sutra_ro;

-- MySQL / MariaDB
CREATE USER 'sutra_ro'@'10.0.0.5' IDENTIFIED BY 'choose-a-strong-one';
GRANT SELECT ON hrdb.* TO 'sutra_ro'@'10.0.0.5';

-- SQL Server
CREATE LOGIN sutra_ro WITH PASSWORD = 'choose-a-strong-one';
USE hrdb; CREATE USER sutra_ro FOR LOGIN sutra_ro;
ALTER ROLE db_datareader ADD MEMBER sutra_ro;

-- Oracle
CREATE USER sutra_ro IDENTIFIED BY "choose-a-strong-one";
GRANT CREATE SESSION TO sutra_ro;
GRANT SELECT ON hr.personnel TO sutra_ro;   -- repeat per table or view
```

Better still, create **views** that leave out columns nobody should query (Aadhaar, phone,
medical details) and allow only those views with *Only these tables* in the portal.

## 4. Teach the agent

The model only sees table and column names, so it guesses what codes mean. Help it in
**Databases → your database**:

- **Notes about the data**: plain sentences, for example
  `personnel.status: S = serving, R = retired` or `Always join units on unit_id`.
- **Example questions with correct SQL**: 10 to 30 real questions officers ask. Format:

  ```
  Q: How many personnel are in each unit?
  SQL: SELECT u.unit_name, COUNT(*) FROM personnel p JOIN units u ON u.unit_id = p.unit_id GROUP BY u.unit_name

  Q: List pending leave applications
  SQL: SELECT * FROM leave_applications WHERE status = 'P'
  ```

  The agent picks the 5 examples closest to each new question. In the chat, an admin can click
  **Save as example** under a correct answer to add it here.

## 5. Chat commands

| Command | What it does |
|---|---|
| `/help` | Tips and commands |
| `/schema` | Tables and columns the agent can see |
| `/refresh` | Re-read the structure after database changes |
| `/run SELECT ...` | Run your own query (it is still checked) |
| `/sql` | Show the last SQL |
| `/csv` | Download the shown rows as CSV (opens in Excel, Hindi text kept) |
| `/export` | Export every row of the last result as CSV (admins; users if allowed in Safety) |
| `/save` | Save the last question and SQL as an example (admin) |
| `/db name`, `/model name` | Switch database or model |
| `/clear` | Clear the screen and follow-up memory |

Keys: **Enter** sends, **Shift+Enter** new line, **↑/↓** previous questions, **Esc** stops.

## 6. How a question is handled

1. The structure (tables, columns, keys, comments) is read once and cached. For big databases only
   the most relevant tables are sent, picked by word overlap with the question and the examples.
2. To write the SQL, the model gets: the rules for your database type, the schema with column comments, the common
   values of short code columns, your notes, up to 5 matching examples, and the last few questions
   with their SQL (for follow-ups). **It never sees rows of personal data.** Code values come only
   from columns with 30 or fewer different values, and columns that look personal (name, phone,
   Aadhaar, address, date of birth, pay, medical, religion, caste) are never read. You can switch
   code learning off per database or list more columns to skip.
3. The SQL is checked: one statement only; it must be `SELECT`/`WITH`/`UNION`; no `INSERT`, `UPDATE`,
   `DELETE`, DDL, `EXEC`, `INTO`, `COPY`, `FOR UPDATE`, `SET`, `ATTACH`, `PRAGMA`; no dangerous functions
   (`xp_cmdshell`, `pg_read_file`, `load_file`, `sleep`, `OPENROWSET`, `utl_http` and more); no system
   catalogs, linked servers or other databases; only tables the agent was allowed to see.
4. It runs inside a read-only transaction (PostgreSQL, MySQL, Oracle), with `PRAGMA query_only` and a
   read-only file for SQLite, with a time limit, and is always rolled back.
5. If the database returns an error, the error goes back to the model to fix (2 tries by default).
6. To explain the answer, the model then gets the question, up to 50 result rows and the totals
   worked out by the code. This uses your local model only; an admin can switch explanations off in
   **Safety**, and then the model never sees result rows.
7. If a list stops at the row limit, a `COUNT(*)` of the same query shows how many rows match in
   total, and **Export all rows** streams the full result as CSV straight from the database.
8. Every question, its SQL, the outcome and who asked is written to the audit log
   (**Audit log** page and `/var/lib/sutra/audit.jsonl`, ready for your SIEM).

## 7. In-house only, and repairs with Claude Code

**What stays inside.** The chat, the model, the database and every answer stay on your server and
network. Three things keep it that way:

1. **Offline lock** (Safety page, on by default): a model server or database address that is on the
   public internet is refused when you save it, test it, or ask a question.
2. **Kernel firewall for the service**: the installer adds `IPAddressDeny=any` and allows only this
   server and private ranges (10.x, 172.16 to 31.x, 192.168.x). If your office network uses another
   internal range, add it: `sudo SUTRA_ALLOW_NETWORKS=164.100.0.0/16 ./install.sh`.
3. **No outside files**: the web pages load nothing from the internet, and a strict Content Security
   Policy stops them from connecting anywhere but the server itself.

Installing and upgrading need internet once (or the offline wheel folder in section 11), and so
does pulling a model into Ollama.

**When something needs fixing.** Only a portal admin with a login on the server can do this:

1. Open **Repair** in the portal (or run the script below, which does the same). Repair mode pauses
   chat for users; admins can still test.
2. On the server, in your copy of the project: `git pull && ./repair-with-claude.sh`
   - It needs Claude Code installed for your user (`npm install -g @anthropic-ai/claude-code`) and
     internet access for the length of the session, as your security rules allow.
   - It writes a **redacted health report** (settings, versions, connection checks, recent error types;
     no passwords, keys, usernames, addresses, questions or data values) and opens Claude Code with
     the project rules in `CLAUDE.md`. Claude asks before every command or change.
3. When it is fixed, the script offers `sudo ./install.sh` to install the fix and turns repair mode off.
4. Close the server's internet access again.

While connected, Claude Code sends the code and whatever it reads to Anthropic's servers, so the
rules in `CLAUDE.md` forbid it from reading employee data or Sutra AI's data folder, and that folder
belongs to the `sutra` service account, so it cannot be read without your sudo approval.

The same report is available any time with `sudo sutra-admin doctor` (add `--full` for an
unredacted copy to keep on the server).

## 8. Large databases (lakhs of rows)

- **Indexes decide speed.** Questions filter and join on columns like `unit_id`, `status`,
  `home_state` and dates. Index the ones people ask about; the agent cannot fix a slow table.
- **Give it views.** A view such as `v_employee_summary` that joins the usual tables and leaves out
  private columns makes answers both faster and more accurate. Allow it with *Only these tables*.
- **Point it at a reporting copy** (read replica or nightly copy) if the live database is busy.
- **Write column comments** (`COMMENT ON COLUMN ...` in PostgreSQL, extended properties in SQL Server)
  or use the Notes box: "status S = serving" is the single biggest accuracy gain.
- **Code learning**: PostgreSQL reads them from its own statistics (`pg_stats`, kept fresh by
  autovacuum or `ANALYZE`), so it costs nothing. Other databases sample the first 20,000 rows of each
  short text column, at most once per structure refresh (`/refresh`).
- **Limits**: lists stop at 500 rows on screen (Safety page), queries stop after 30 seconds, and a full
  export stops at 3 lakh rows and 3 minutes. Raise them in **Safety** if you need to.
- **Model size**: a 7B model handles single-table and simple join questions. For many-table joins, a
  14B or 32B coder model (Qwen2.5-Coder-14B/32B, XiYanSQL-QwenCoder-32B) is noticeably better.

## 9. Admin tool

```bash
sudo sutra-admin users                       # list portal users
sudo sutra-admin create-user ravi            # add a chat-only user (asks for password)
sudo sutra-admin create-user ops --role admin
sudo sutra-admin set-password admin          # reset a password
sudo sutra-admin check                       # test the default model and every database
sudo sutra-admin ask "how many units are there?" --csv /tmp/units.csv
sudo sutra-admin doctor                      # redacted health report
sudo sutra-admin repair-mode on              # pause chat for users (off to reopen)
```

Logs: `sudo journalctl -u sutra -f`. Settings file: `/etc/sutra/sutra.env`.

## 10. Backups

Back up the whole `/var/lib/sutra` folder. It holds the users, connections, examples, audit log
and `secret.key`. **Without `secret.key`, saved database passwords cannot be decrypted**: keep the
backup as safe as the passwords themselves.

## 11. Server without internet (air-gapped)

On a machine with internet, the **same Ubuntu and Python version** as the server:

```bash
git clone https://github.com/nehraeduhub/chanakya-sql-agent.git
cd chanakya-sql-agent && mkdir wheels
pip download -d wheels pip setuptools wheel ".[all]"
```

Scan and copy the folder to the server, then install with
`sudo SUTRA_OFFLINE_WHEELS=$PWD/wheels ./install.sh`. The installer then installs only from that folder.

## 12. Troubleshooting

- **Model test fails with "Cannot reach the model server"**: is Ollama running (`systemctl status ollama`)?
  If Ollama is on another machine, start it with `OLLAMA_HOST=0.0.0.0` and use that machine's IP.
- **Slow answers**: a 7B model on CPU takes 10 to 60 seconds per question. Raise *Answer timeout* on the
  model page if needed. A GPU brings this to a few seconds.
- **SQL Server**: the default driver is `pymssql`. For a named instance, use the instance's port.
  For encrypted connections or Windows-only options, use *SQL Server (ODBC driver)* after installing
  Microsoft's `msodbcsql18` package, and add options such as `TrustServerCertificate=yes`.
- **Oracle**: put the *service name* in the database field.
- **SQLite**: the `sutra` account must be able to read the file. Files under `/home` are readable
  only if their permissions allow it.
- **Wrong tables or columns**: add notes and examples (section 4), hide unrelated tables, or try a
  bigger or SQL-tuned model such as XiYanSQL-QwenCoder or Arctic-Text2SQL.

## 13. Development and tests

```bash
python3 -m venv venv && . venv/bin/activate
pip install -e ".[all]"
python -m unittest discover -s tests -t .      # 42 tests, uses a stand-in model server

# Real PostgreSQL with 2 lakh made-up employees (8 more tests):
psql -d hrdemo -f sample/make_pg_demo.sql
SUTRA_TEST_PG_URL=postgresql://sutra_ro:PASS@127.0.0.1:5432/hrdemo python -m unittest tests.test_postgres
python sample/make_sample_db.py                # made-up HR database: sample/demo.db
sutra-admin --data-dir ./data create-user admin --role admin
sutra-admin --data-dir ./data serve         # http://127.0.0.1:8085
```

`tests/fake_llm.py` is a stand-in model server for tests. It returns fixed SQL and does not measure
how well a real model writes SQL; test that with your own questions and examples.

---

Built by RJ Nehra · Tech Guardians. MIT licence.
