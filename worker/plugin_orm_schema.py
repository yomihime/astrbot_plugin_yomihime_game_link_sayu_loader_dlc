"""Additive reconciliation of plugin tables after startup hooks have finished."""

from dataclasses import dataclass
import re

from port_errors import Unsupported


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


# Quoted SQL strings and identifiers cannot split a table declaration.
_SQL = re.compile(
    r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\]|--[^\n]*|/\*.*?\*/|[(),]|[^'"\x60\[(),/\-]+|.""",
    re.S,
)
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_LITERAL = r"(?:NULL|TRUE|FALSE|[-+]?[0-9]+(?:\.[0-9]+)?|'(?:[^']|'')*')"
_MOD = rf"(?:NOT\s+NULL|NULL|DEFAULT\s+{_LITERAL})"
_COLUMN = re.compile(
    rf'\s*(?:"({_NAME})"|({_NAME}))\s+'
    rf"(?:INTEGER|INT|BIGINT|TEXT|VARCHAR(?:\(\d+\))?|REAL|FLOAT|BOOLEAN|BLOB|JSON|DATETIME)"
    rf"(?:\s+{_MOD})*\s*",
    re.I,
)


def column_parts(ddl):
    parts, current, depth = [], [], 0
    for token in _SQL.findall(ddl):
        if token.startswith(("--", "/*")):
            raise Unsupported("unsupported commented table migration")
        if token == "(":
            depth += 1
            if depth == 1:
                continue
        if token == ")":
            depth -= 1
            if depth == 0:
                parts.append("".join(current))
                return parts
        if depth == 1 and token == ",":
            parts.append("".join(current))
            current.clear()
        elif depth:
            current.append(token)
    raise Unsupported("unsupported table declaration")


# For tables that actually need modification, pragma metadata does not expose
# CHECK expressions or collations. Preserve those declarations conservatively.
_CONSTRAINT = re.compile(
    r"\b(?:CHECK|COLLATE|UNIQUE|REFERENCES|FOREIGN|GENERATED)\b", re.I
)


def constraints(ddl):
    # Preserve literals verbatim. Treat differently spelled expressions as
    # unsupported instead of assuming that their semantics are equivalent.
    return sorted(
        part.strip() for part in column_parts(ddl) if _CONSTRAINT.search(part)
    )


@dataclass
class Table:
    name: str
    ddl: str
    columns: dict
    indexes: dict
    has_triggers: bool
    foreign_tables: set


def columns(execute, table):
    return {
        row[1].casefold(): tuple(row[2:])
        for row in execute(f"PRAGMA main.table_xinfo({quoted(table)})")
    }


def snapshot(execute, models):
    """Read only physical definitions of tables belonging to registered models."""
    schema = {}
    for name, sql in execute(
        "SELECT name, sql FROM main.sqlite_master WHERE type='table'"
    ):
        if name.casefold() not in models:
            continue
        indexes = {
            idx: ddl
            for idx, ddl in execute(
                "SELECT name,sql FROM main.sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
                (name,),
            )
        }
        triggered = next(
            iter(
                execute(
                    "SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1",
                    (name,),
                )
            ),
            None,
        )
        schema[name.casefold()] = Table(
            name,
            sql,
            columns(execute, name),
            indexes,
            triggered is not None,
            {
                r[2].casefold()
                for r in execute(f"PRAGMA main.foreign_key_list({quoted(name)})")
            },
        )
    return schema


def reconcile(execute, schema, models):
    """The caller supplies one checked owner connection inside a write transaction."""
    objects = {
        name.casefold(): (typ, sql)
        for name, typ, sql in execute("SELECT name,type,sql FROM main.sqlite_master")
    }
    for name, table in schema.items():
        found = objects.get(name)
        if found is None:
            if (
                table.has_triggers
                or table.columns.keys() != models[name]
                or table.foreign_tables - {name}
                or not re.match(r"CREATE\s+TABLE\s+", table.ddl, re.I)
            ):
                raise Unsupported("only ordinary new plugin tables can be copied")
            execute(table.ddl)
            for sql in table.indexes.values():
                execute(sql)
            continue
        if found[0] != "table":
            raise Unsupported("plugin table conflicts with another schema object")
        if found[1] == table.ddl:
            continue
        existing = columns(execute, table.name)
        # Ignore historical columns outside the model; the existing per-operation
        # physical schema guards still enforce their own stricter permissions.
        wanted = models[name]
        missing = wanted.intersection(table.columns).difference(existing)
        if not missing:
            # An old DB may legitimately use earlier defaults or extra fields.
            # No DDL or compatibility upgrade is claimed for that table.
            continue
        old_triggers = execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1",
            (table.name,),
        )
        if (
            table.has_triggers
            or next(iter(old_triggers), None) is not None
            or existing.keys() - table.columns.keys()
            or constraints(found[1]) != constraints(table.ddl)
            or found[1].rsplit(")", 1)[-1].strip().upper()
            != table.ddl.rsplit(")", 1)[-1].strip().upper()
        ):
            raise Unsupported("ambiguous additive plugin schema change")
        for key, old in existing.items():
            final = table.columns[key]
            if old[0].upper() != final[0].upper() or old[1:] != final[1:]:
                raise Unsupported("incompatible existing plugin column")
        parts = column_parts(table.ddl)
        for key in table.columns:
            if key not in missing:
                continue
            matches = [
                part
                for part in parts
                if (match := _COLUMN.fullmatch(part))
                and (match[1] or match[2]).casefold() == key
            ]
            col = re.compile(rf"(?<!\w){re.escape(key)}(?!\w)", re.I)
            _, not_null, default, pk, hidden = table.columns[key]
            if (
                len(matches) != 1
                or pk
                or hidden
                or (not_null and (default is None or default.upper() == "NULL"))
                or any(col.search(part) for part in parts if part not in matches)
            ):
                raise Unsupported("unsupported additive plugin column definition")
            execute(f"ALTER TABLE {quoted(table.name)} ADD COLUMN {matches[0]}")
        # Adding a column may require an index for uniqueness. Reject existing
        # index drift instead of introducing a weaker or unrelated constraint.
        user_indexes = dict(
            iter(
                execute(
                    "SELECT name,sql FROM main.sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
                    (table.name,),
                )
            )
        )
        if any(table.indexes.get(idx) != sql for idx, sql in user_indexes.items()):
            raise Unsupported("incompatible owner index")
        for idx, sql in table.indexes.items():
            if idx in user_indexes:
                continue
            if idx.casefold() in objects or not any(
                re.search(rf"(?<!\w){re.escape(key)}(?!\w)", sql, re.I)
                for key in missing
            ):
                raise Unsupported("incompatible plugin index")
            execute(sql)
