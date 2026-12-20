"""Reads the database structure (tables, views, columns, keys) so the model knows what exists.

Only structure is read here, never row data.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field

from sqlalchemy import inspect
from sqlalchemy.engine import Engine


@dataclass
class Column:
    name: str
    type: str
    nullable: bool = True
    primary_key: bool = False
    comment: str = ""
    values: list[str] = field(default_factory=list)   # common values of short code columns


@dataclass
class Table:
    name: str
    schema: str | None
    kind: str  # "table" or "view"
    columns: list[Column] = field(default_factory=list)
    foreign_keys: list[tuple[list[str], str, list[str]]] = field(default_factory=list)
    comment: str = ""

    @property
    def full_name(self) -> str:
        return f"{self.schema}.{self.name}" if self.schema else self.name

    def to_text(self) -> str:
        cols = []
        for c in self.columns:
            bits = [c.name, c.type]
            if c.primary_key:
                bits.append("PK")
            notes = []
            if c.comment:
                notes.append(c.comment)
            if c.values:
                notes.append("values: " + ", ".join(_quote(v) for v in c.values))
            if notes:
                bits.append("-- " + "; ".join(notes))
            cols.append("  " + " ".join(bits))
        lines = [f"{self.kind.upper()} {self.full_name}" + (f"  -- {self.comment}" if self.comment else "")]
        lines += cols
        for local, ref_table, ref_cols in self.foreign_keys:
            lines.append(f"  FK ({', '.join(local)}) -> {ref_table}({', '.join(ref_cols)})")
        return "\n".join(lines)


def _quote(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _match(name: str, patterns: list[str]) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatch(low, p.lower()) for p in patterns)


class SchemaCatalog:
    def __init__(self, tables: list[Table]):
        self.tables = tables
        self._by_name = {}
        for t in tables:
            self._by_name[t.name.lower()] = t
            self._by_name[t.full_name.lower()] = t

    # --------------------------------------------------------------- building
    @classmethod
    def from_engine(
        cls,
        engine: Engine,
        schemas: list[str] | None = None,
        include: list[str] | None = None,
        exclude: list[str] | None = None,
        include_views: bool = True,
    ) -> "SchemaCatalog":
        insp = inspect(engine)
        schema_list: list[str | None] = list(schemas) if schemas else [None]
        tables: list[Table] = []
        for sch in schema_list:
            names = [("table", n) for n in insp.get_table_names(schema=sch)]
            if include_views:
                try:
                    names += [("view", n) for n in insp.get_view_names(schema=sch)]
                except NotImplementedError:
                    pass
            for kind, name in sorted(names, key=lambda x: x[1].lower()):
                full = f"{sch}.{name}" if sch else name
                if include and not (_match(name, include) or _match(full, include)):
                    continue
                if exclude and (_match(name, exclude) or _match(full, exclude)):
                    continue
                tables.append(_read_table(insp, name, sch, kind))
        return cls(tables)

    # ---------------------------------------------------------------- queries
    def get(self, name: str) -> Table | None:
        return self._by_name.get(name.lower())

    def names(self) -> set[str]:
        out = set()
        for t in self.tables:
            out.add(t.name.lower())
            out.add(t.full_name.lower())
        return out

    def to_text(self, tables: list[Table] | None = None) -> str:
        return "\n\n".join(t.to_text() for t in (tables if tables is not None else self.tables))

    def select_for_question(self, question: str, max_chars: int, max_tables: int,
                            hint_text: str = "") -> list[Table]:
        """Pick the tables most likely needed, when the full schema is too big for the prompt.

        Simple and offline: scores tables by word overlap between the question
        (plus matching examples) and table/column names, then adds tables linked
        by foreign keys.
        """
        if len(self.to_text()) <= max_chars:
            return list(self.tables)

        words = _words(question + " " + hint_text)
        scored = []
        for t in self.tables:
            tw = _words(t.name + " " + t.comment)
            cw = _words(" ".join(c.name + " " + c.comment for c in t.columns))
            score = 3 * len(words & tw) + len(words & cw)
            # explicit table name mention is a strong signal
            if t.name.lower() in question.lower():
                score += 10
            scored.append((score, t))
        scored.sort(key=lambda x: (-x[0], x[1].name))
        chosen: list[Table] = [t for s, t in scored if s > 0][:max_tables]
        if not chosen:
            chosen = [t for _, t in scored[:max_tables]]

        # add FK neighbours of chosen tables
        for t in list(chosen):
            for _, ref, _ in t.foreign_keys:
                n = self.get(ref)
                if n and n not in chosen and len(chosen) < max_tables:
                    chosen.append(n)

        # trim to size
        out, size = [], 0
        for t in chosen:
            txt = len(t.to_text()) + 2
            if out and size + txt > max_chars:
                break
            out.append(t)
            size += txt
        return out


def _words(text: str) -> set[str]:
    parts = re.split(r"[^0-9a-zA-Z\u0900-\u097F]+", text.lower())
    out = set()
    for p in parts:
        if len(p) < 3:
            continue
        out.add(p)
        if p.endswith("s") and len(p) > 3:
            out.add(p[:-1])
    # split snake_case / tbl prefixes handled by the regex above
    return out - {"the", "and", "for", "from", "with", "all", "how", "many", "list", "show", "what", "which", "who", "are", "was", "has"}


def _read_table(insp, name: str, schema: str | None, kind: str) -> Table:
    pk_cols: set[str] = set()
    try:
        pk_cols = set(insp.get_pk_constraint(name, schema=schema).get("constrained_columns") or [])
    except Exception:
        pass
    cols = []
    for c in insp.get_columns(name, schema=schema):
        try:
            ctype = str(c["type"])
        except Exception:
            ctype = "UNKNOWN"
        cols.append(Column(
            name=c["name"], type=ctype, nullable=bool(c.get("nullable", True)),
            primary_key=c["name"] in pk_cols, comment=(c.get("comment") or "").strip(),
        ))
    fks = []
    try:
        for fk in insp.get_foreign_keys(name, schema=schema):
            ref = fk.get("referred_table")
            if not ref:
                continue
            rs = fk.get("referred_schema")
            fks.append((fk.get("constrained_columns") or [], f"{rs}.{ref}" if rs else ref,
                        fk.get("referred_columns") or []))
    except Exception:
        pass
    comment = ""
    try:
        comment = (insp.get_table_comment(name, schema=schema) or {}).get("text") or ""
    except Exception:
        pass
    return Table(name=name, schema=schema, kind=kind, columns=cols, foreign_keys=fks, comment=comment.strip())
