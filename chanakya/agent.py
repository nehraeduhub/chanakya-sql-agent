"""The agent loop: question -> schema -> model writes SQL -> validate -> run -> (retry once) -> answer."""

from __future__ import annotations

import datetime as dt
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .executor import DBSettings, ExecutionError, Executor, QueryResult, dialect_of
from .llm import LLMClient, LLMConfig, LLMError
from .schema import SchemaCatalog, _words
from .validator import QueryValidator, extract_sql

Emit = Callable[[dict], None]

DIALECT_NAMES = {
    "sqlite": "SQLite", "postgresql": "PostgreSQL", "mysql": "MySQL/MariaDB",
    "mssql": "Microsoft SQL Server (T-SQL)", "oracle": "Oracle",
}
DIALECT_HINTS = {
    "sqlite": "Use LIMIT n. Today is date('now'). Dates are usually stored as TEXT 'YYYY-MM-DD'.",
    "postgresql": "Use LIMIT n. Use CURRENT_DATE / NOW(). Use ILIKE for case-insensitive search.",
    "mysql": "Use LIMIT n. Use CURDATE() / NOW(). Quote names with backticks only if needed.",
    "mssql": "Use SELECT TOP n (never LIMIT). Use GETDATE(), DATEADD, DATEDIFF. Quote names with [ ] only if needed.",
    "oracle": "Use FETCH FIRST n ROWS ONLY (never LIMIT). Use SYSDATE. No semicolon at the end.",
}


@dataclass
class Example:
    question: str
    sql: str


def parse_examples(text: str) -> list[Example]:
    """Parse blocks like:
        Q: How many personnel are in each unit?
        SQL: SELECT ... ;
    separated by blank lines. SQL may continue over several lines."""
    out, q, sql_lines, mode = [], None, [], None
    for line in (text or "").splitlines() + [""]:
        s = line.strip()
        if s.upper().startswith("Q:"):
            if q and sql_lines:
                out.append(Example(q, "\n".join(sql_lines).strip()))
            q, sql_lines, mode = s[2:].strip(), [], "q"
        elif s.upper().startswith("SQL:"):
            sql_lines, mode = [s[4:].strip()], "sql"
        elif mode == "sql" and s:
            sql_lines.append(line.rstrip())
        elif not s and mode == "sql":
            if q and sql_lines:
                out.append(Example(q, "\n".join(sql_lines).strip()))
            q, sql_lines, mode = None, [], None
    return [e for e in out if e.question and e.sql]


@dataclass
class AgentOptions:
    max_rows: int = 500
    query_timeout_seconds: int = 30
    max_retries: int = 1
    add_row_limit: bool = True
    summarize_results: bool = False
    summarize_max_rows: int = 20
    max_schema_chars: int = 12000
    max_tables_in_prompt: int = 15
    allow_cross_database: bool = False


@dataclass
class DatabaseProfile:
    """Everything the agent needs to know about one database."""
    name: str
    settings: DBSettings
    schemas: list[str] = field(default_factory=list)
    include_tables: list[str] = field(default_factory=list)
    exclude_tables: list[str] = field(default_factory=list)
    blocked_tables: list[str] = field(default_factory=list)
    notes: str = ""
    examples: str = ""


@dataclass
class AgentResult:
    status: str                      # ok | blocked | error | cannot_answer | llm_error
    question: str
    sql: str = ""
    result: QueryResult | None = None
    answer: str = ""
    error: str = ""
    attempts: int = 0
    duration_ms: int = 0


class Agent:
    def __init__(self, executor: Executor | None = None):
        self.executor = executor or Executor()
        self._catalogs: dict[str, tuple[SchemaCatalog, float]] = {}
        self._lock = threading.Lock()

    # --------------------------------------------------------------- schema
    def catalog(self, db: DatabaseProfile, refresh: bool = False) -> SchemaCatalog:
        key = db.settings.key or db.name
        with self._lock:
            hit = self._catalogs.get(key)
        if hit and not refresh:
            return hit[0]
        cat = SchemaCatalog.from_engine(
            self.executor.engine(db.settings), schemas=db.schemas or None,
            include=db.include_tables or None,
            exclude=(db.exclude_tables or []) + (db.blocked_tables or []),
        )
        with self._lock:
            self._catalogs[key] = (cat, time.time())
        return cat

    def validator(self, db: DatabaseProfile, opts: AgentOptions, cat: SchemaCatalog) -> QueryValidator:
        return QueryValidator(dialect_of(db.settings), known_tables=cat.names(),
                              blocked_tables=db.blocked_tables, max_rows=opts.max_rows,
                              add_row_limit=opts.add_row_limit, allow_cross_database=opts.allow_cross_database)

    # --------------------------------------------------------------- prompt
    def build_messages(self, question: str, db: DatabaseProfile, cat: SchemaCatalog, opts: AgentOptions,
                       history: list[dict] | None = None) -> tuple[list[dict], int]:
        dialect = dialect_of(db.settings)
        examples = parse_examples(db.examples)
        qw = _words(question)
        examples.sort(key=lambda e: -len(qw & _words(e.question)))
        picked = examples[:5]
        hint_text = " ".join(e.question + " " + e.sql for e in picked)
        tables = cat.select_for_question(question, opts.max_schema_chars, opts.max_tables_in_prompt, hint_text)

        system = [
            f"You are Chanakya, an expert {DIALECT_NAMES.get(dialect, dialect)} SQL writer.",
            "Write ONE read-only SELECT query that answers the user's question, using only the tables",
            "and columns in the schema below. The question may be in English, Hindi or Hinglish.",
            "",
            "Rules:",
            "- Reply with only the SQL inside a ```sql code block. No explanation.",
            "- Use only tables and columns that appear in the schema. Never invent names.",
            "- Never write INSERT, UPDATE, DELETE, CREATE, DROP, ALTER, EXEC or more than one statement.",
            f"- {DIALECT_HINTS.get(dialect, '')}",
            "- For 'top', 'latest' or 'highest' questions use ORDER BY.",
            "- Give result columns short readable aliases.",
            "- If the schema cannot answer the question, reply exactly: CANNOT_ANSWER: <short reason>",
            f"- Today's date is {dt.date.today().isoformat()}.",
            "",
            "Schema:",
            cat.to_text(tables) or "(no tables visible to this login)",
        ]
        if db.notes.strip():
            system += ["", "Notes about this database from the administrator:", db.notes.strip()]
        if picked:
            system += ["", "Example questions with correct SQL for this database:"]
            for e in picked:
                system += [f"Q: {e.question}", f"SQL: {e.sql}", ""]
        messages = [{"role": "system", "content": "\n".join(system)}]
        for turn in (history or [])[-3:]:
            if turn.get("question") and turn.get("sql"):
                messages.append({"role": "user", "content": str(turn["question"])[:1000]})
                messages.append({"role": "assistant", "content": f"```sql\n{str(turn['sql'])[:4000]}\n```"})
        messages.append({"role": "user", "content": question})
        return messages, len(tables)

    # ------------------------------------------------------------------ ask
    def ask(self, question: str, db: DatabaseProfile, llm_cfg: LLMConfig, opts: AgentOptions,
            history: list[dict] | None = None, emit: Emit | None = None) -> AgentResult:
        emit = emit or (lambda e: None)
        t0 = time.monotonic()
        res = AgentResult(status="error", question=question)

        def finish(r: AgentResult) -> AgentResult:
            r.duration_ms = int((time.monotonic() - t0) * 1000)
            emit({"type": "done", "status": r.status, "duration_ms": r.duration_ms, "attempts": r.attempts})
            return r

        emit({"type": "step", "id": "schema", "text": f"Reading the structure of {db.name}"})
        try:
            cat = self.catalog(db)
        except Exception as e:  # noqa: BLE001
            res.error = f"Cannot read the database structure: {_first_line(e)}"
            emit({"type": "error", "text": res.error})
            return finish(res)
        messages, n_tables = self.build_messages(question, db, cat, opts, history)
        emit({"type": "step_done", "id": "schema",
              "text": f"{len(cat.tables)} tables and views found, {n_tables} sent to the model"})

        llm = LLMClient(llm_cfg)
        validator = self.validator(db, opts, cat)
        for attempt in range(1, opts.max_retries + 2):
            res.attempts = attempt
            emit({"type": "step", "id": f"gen{attempt}",
                  "text": "Writing SQL" if attempt == 1 else "Fixing the SQL"})
            try:
                reply = llm.chat(messages)
            except LLMError as e:
                res.status, res.error = "llm_error", str(e)
                emit({"type": "error", "text": res.error})
                return finish(res)
            if reply.strip().upper().startswith("CANNOT_ANSWER"):
                res.status = "cannot_answer"
                res.error = reply.split(":", 1)[1].strip() if ":" in reply else "The model could not answer from this schema."
                emit({"type": "cannot_answer", "text": res.error})
                return finish(res)
            sql = extract_sql(reply)
            res.sql = sql
            emit({"type": "sql", "sql": sql, "attempt": attempt})

            check = validator.validate(sql)
            if not check.ok:
                res.status, res.error = "blocked", check.reason
                emit({"type": "blocked", "text": check.reason})
                messages += [{"role": "assistant", "content": reply},
                             {"role": "user", "content": f"That query was rejected: {check.reason} "
                                                         "Write a corrected read-only SELECT. Reply with the SQL only."}]
                continue

            emit({"type": "step", "id": f"run{attempt}", "text": "Running the query (read-only)"})
            try:
                qr = self.executor.run(db.settings, check.sql, opts.max_rows, opts.query_timeout_seconds)
            except ExecutionError as e:
                res.status, res.error = "error", str(e)
                emit({"type": "db_error", "text": res.error})
                messages += [{"role": "assistant", "content": reply},
                             {"role": "user", "content": f"The database returned this error: {res.error}\n"
                                                         "Fix the query. Reply with the SQL only."}]
                continue

            res.status, res.result, res.sql, res.error = "ok", qr, check.sql, ""
            emit({"type": "result", "columns": qr.columns, "rows": qr.rows, "truncated": qr.truncated,
                  "row_count": len(qr.rows), "duration_ms": qr.duration_ms, "max_rows": opts.max_rows})
            if opts.summarize_results and qr.columns:
                emit({"type": "step", "id": "sum", "text": "Writing a short answer"})
                try:
                    res.answer = self._summarize(llm, question, qr, opts.summarize_max_rows)
                    emit({"type": "answer", "text": res.answer})
                except LLMError as e:
                    emit({"type": "note", "text": f"Could not write a summary: {e}"})
            return finish(res)
        return finish(res)

    def run_sql(self, sql: str, db: DatabaseProfile, opts: AgentOptions, emit: Emit | None = None) -> AgentResult:
        """Run SQL typed by the user (still validated)."""
        emit = emit or (lambda e: None)
        t0 = time.monotonic()
        res = AgentResult(status="error", question="(SQL typed by user)", sql=sql, attempts=1)
        try:
            cat = self.catalog(db)
        except Exception as e:  # noqa: BLE001
            res.error = f"Cannot read the database structure: {_first_line(e)}"
            emit({"type": "error", "text": res.error})
            emit({"type": "done", "status": res.status})
            return res
        check = self.validator(db, opts, cat).validate(sql)
        emit({"type": "sql", "sql": sql, "attempt": 1})
        if not check.ok:
            res.status, res.error = "blocked", check.reason
            emit({"type": "blocked", "text": check.reason})
        else:
            emit({"type": "step", "id": "run1", "text": "Running the query (read-only)"})
            try:
                qr = self.executor.run(db.settings, check.sql, opts.max_rows, opts.query_timeout_seconds)
                res.status, res.result, res.sql = "ok", qr, check.sql
                emit({"type": "result", "columns": qr.columns, "rows": qr.rows, "truncated": qr.truncated,
                      "row_count": len(qr.rows), "duration_ms": qr.duration_ms, "max_rows": opts.max_rows})
            except ExecutionError as e:
                res.error = str(e)
                emit({"type": "db_error", "text": res.error})
        res.duration_ms = int((time.monotonic() - t0) * 1000)
        emit({"type": "done", "status": res.status, "duration_ms": res.duration_ms, "attempts": 1})
        return res

    @staticmethod
    def _summarize(llm: LLMClient, question: str, qr: QueryResult, max_rows: int) -> str:
        sample = [qr.columns] + qr.rows[:max_rows]
        table = "\n".join(" | ".join("" if v is None else str(v) for v in r) for r in sample)
        more = f"\n(showing {min(max_rows, len(qr.rows))} of {len(qr.rows)} rows)" if len(qr.rows) > max_rows else ""
        msgs = [
            {"role": "system", "content": "Answer the user's question in one or two plain sentences using only "
                                          "the query result given. Use the same language as the question. "
                                          "Do not invent numbers."},
            {"role": "user", "content": f"Question: {question}\n\nQuery result:\n{table}{more}"},
        ]
        return re.sub(r"\s+", " ", llm.chat(msgs)).strip()[:1000]


def _first_line(e: Exception) -> str:
    s = str(e).strip()
    return s.splitlines()[0][:300] if s else type(e).__name__
