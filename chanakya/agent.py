"""The agent loop: question -> schema -> model writes SQL -> validate -> run -> (retry once) -> answer."""

from __future__ import annotations

import datetime as dt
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
    "sqlite": [
        "Use LIMIT n. Today is date('now'). Dates are usually TEXT 'YYYY-MM-DD'; compare them as text or with date().",
        "Use LIKE for search (case-insensitive for English letters).",
    ],
    "postgresql": [
        "Use LIMIT n (never TOP). Today: CURRENT_DATE; now: NOW().",
        "Search names and text with ILIKE '%word%' (case-insensitive).",
        "Dates: date_trunc('month', col), EXTRACT(YEAR FROM col), age(col), col >= CURRENT_DATE - INTERVAL '30 days'.",
        "Conditional counts: COUNT(*) FILTER (WHERE ...). Lists in one cell: string_agg(col, ', ').",
        "Cast only when needed, e.g. col::date. Write schema.table when the schema shows a schema.",
        "Divide with ROUND(100.0 * a / NULLIF(b, 0), 1) for percentages.",
    ],
    "mysql": [
        "Use LIMIT n. Today: CURDATE(); now: NOW(). Dates: DATE_FORMAT, YEAR(col), DATEDIFF(a, b), DATE_SUB(CURDATE(), INTERVAL 30 DAY).",
        "Search text with LIKE '%word%'. Lists in one cell: GROUP_CONCAT(col SEPARATOR ', ').",
    ],
    "mssql": [
        "Use SELECT TOP n (never LIMIT). Paging needs ORDER BY ... OFFSET n ROWS FETCH NEXT m ROWS ONLY.",
        "Today: CAST(GETDATE() AS date). Dates: DATEADD(day, -30, GETDATE()), DATEDIFF(year, col, GETDATE()), YEAR(col), MONTH(col), EOMONTH(col).",
        "Search text with LIKE N'%word%' (put N before text literals, needed for Hindi text).",
        "No ILIKE, no :: casts, no TRUE/FALSE (use 1/0). Use ISNULL or COALESCE. Lists in one cell: STRING_AGG(col, ', ').",
        "ORDER BY is not allowed inside a subquery or CTE unless it has TOP. Write dbo.table when the schema shows a schema.",
        "Divide with CAST(a AS decimal(10,2)) * 100 / NULLIF(b, 0) for percentages, because int / int drops decimals.",
    ],
    "oracle": [
        "Use FETCH FIRST n ROWS ONLY (never LIMIT or TOP). Today: TRUNC(SYSDATE). No semicolon at the end.",
        "Dates: ADD_MONTHS, MONTHS_BETWEEN, EXTRACT(YEAR FROM col). Search text with UPPER(col) LIKE UPPER('%word%').",
    ],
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
    max_retries: int = 2
    add_row_limit: bool = True
    summarize_results: bool = True
    summarize_max_rows: int = 50
    max_schema_chars: int = 12000
    max_tables_in_prompt: int = 15
    allow_cross_database: bool = False
    count_total: bool = True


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
    profile_values: bool = True
    never_sample: list[str] = field(default_factory=list)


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
    total_rows: int | None = None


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
        if db.profile_values:
            from .values import learn_values
            learn_values(self.executor, db.settings, cat, db.never_sample)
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
            *[f"- {h}" for h in DIALECT_HINTS.get(dialect, [])],
            "- When the question asks how many, return counts (COUNT, GROUP BY), not every row.",
            "- When listing people or records, select only the useful columns, not SELECT *.",
            "- Where the schema lists values for a column, filter with exactly those values.",
            "- For 'top', 'latest' or 'highest' questions use ORDER BY.",
            "- Join tables only on the foreign keys or matching id columns shown.",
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

        first = (db.settings.key or db.name) not in self._catalogs
        emit({"type": "step", "id": "schema", "text": f"Reading the structure of {db.name}"
              + (" (the first time can take up to a minute)" if first else "")})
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
                  "row_count": len(qr.rows), "duration_ms": qr.duration_ms, "max_rows": opts.max_rows,
                  "export_sql": check.original})
            if qr.truncated and opts.count_total:
                res.total_rows = self._count(db, validator, check.original, opts, emit)
            if opts.summarize_results and qr.columns:
                emit({"type": "step", "id": "sum", "text": "Explaining the result"})
                try:
                    res.answer = self._summarize(llm, question, qr, opts.summarize_max_rows, res.total_rows)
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
                      "row_count": len(qr.rows), "duration_ms": qr.duration_ms, "max_rows": opts.max_rows,
                      "export_sql": check.original})
                if qr.truncated and opts.count_total:
                    res.total_rows = self._count(db, self.validator(db, opts, cat), check.original, opts, emit)
            except ExecutionError as e:
                res.error = str(e)
                emit({"type": "db_error", "text": res.error})
        res.duration_ms = int((time.monotonic() - t0) * 1000)
        emit({"type": "done", "status": res.status, "duration_ms": res.duration_ms, "attempts": 1})
        return res

    def _count(self, db: DatabaseProfile, validator: QueryValidator, sql: str, opts: AgentOptions,
               emit: Emit) -> int | None:
        csql = validator.count_sql(sql)
        if not csql:
            return None
        try:
            r = self.executor.run(db.settings, csql, 2, opts.query_timeout_seconds)
            total = int(r.rows[0][0])
        except (ExecutionError, IndexError, TypeError, ValueError):
            return None
        emit({"type": "total", "count": total})
        return total

    @staticmethod
    def _summarize(llm: LLMClient, question: str, qr: QueryResult, max_rows: int,
                   total_rows: int | None = None) -> str:
        """A short written answer. The numbers it may use are worked out here in code and given to the
        model as facts, so it explains rather than calculates."""
        if not qr.rows:
            return "No records match this question."
        sample = [qr.columns] + qr.rows[:max_rows]
        table = "\n".join(" | ".join("" if v is None else str(v) for v in r) for r in sample)
        facts = [f"Rows returned: {len(qr.rows)}" + (" (the row limit was reached)" if qr.truncated else "")]
        if total_rows is not None:
            facts.append(f"Rows matching in total: {total_rows}")
        for i, col in enumerate(qr.columns):
            nums = [r[i] for r in qr.rows if isinstance(r[i], (int, float)) and not isinstance(r[i], bool)]
            if len(nums) >= 2 and len(nums) == len([r for r in qr.rows if r[i] is not None]) and not qr.truncated:
                total = sum(nums)
                facts.append(f"Column {col}: total {round(total, 2)}, highest {max(nums)}, lowest {min(nums)}")
                if len(qr.columns) == 2 and total:
                    top = max(qr.rows, key=lambda r: r[i] if isinstance(r[i], (int, float)) else -1)
                    facts.append(f"Largest group: {top[1 - i]} with {top[i]} ({round(100 * top[i] / total, 1)}% of {round(total, 2)})")
        shown = f"\n(showing the first {max_rows} of {len(qr.rows)} rows)" if len(qr.rows) > max_rows else ""
        msgs = [
            {"role": "system", "content": (
                "You explain database query results to an officer in plain words.\n"
                "Write 2 to 4 short sentences. Start with the direct answer to the question, with its key "
                "number. Then mention what stands out, such as the highest and lowest groups or a share in "
                "percent. If not every matching row is shown, say how many match in total.\n"
                "Use only the facts and the result given. Never invent or estimate numbers. Do not mention SQL, "
                "tables or columns by their technical names. Answer in the same language as the question "
                "(English, Hindi or Hinglish).")},
            {"role": "user", "content": f"Question: {question}\n\nFacts worked out from the full result:\n- "
                                        + "\n- ".join(facts) + f"\n\nResult:\n{table}{shown}"},
        ]
        return llm.chat(msgs).strip()[:2000]


def _first_line(e: Exception) -> str:
    s = str(e).strip()
    return s.splitlines()[0][:300] if s else type(e).__name__
