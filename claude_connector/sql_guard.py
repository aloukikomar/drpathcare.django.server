"""
Checks a SQL query from Claude before it runs.

Allowed: exactly one read-only SELECT (UNION/INTERSECT/EXCEPT and WITH are
fine) that reads only the datasets `bookings`, `payments`, `booking_history`, `enquiries`, `users` (or
CTEs the query itself defines on top of them).

Rejected: anything that writes or changes settings, SELECT INTO, row locks,
schema-qualified or raw table names, table functions, and functions that can
read other data or the server (query_to_xml, dblink, pg_*, current_setting…).

This is one of several layers: the runner also uses a READ ONLY transaction,
a statement timeout, a row cap and a search_path that doesn't contain the raw
tables. Production adds a read-only DB role + views + row-level security.
"""
from __future__ import annotations

import sqlglot
from sqlglot import exp

from claude_connector.datasets import DATASET_NAMES

MAX_SQL_LENGTH = 8000


class QueryRejected(ValueError):
    """The query isn't allowed; the message is safe to show to Claude."""


# Statement / clause types that must never appear anywhere in the tree.
_FORBIDDEN_NODES = tuple(
    getattr(exp, name)
    for name in (
        "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "AlterColumn",
        "Command", "Set", "SetItem", "Copy", "Transaction", "Commit", "Rollback",
        "Into", "Lock", "Grant", "Revoke", "Use", "Describe", "Pragma", "Analyze",
        "TruncateTable", "LoadData", "Cache", "Uncache", "Refresh", "Kill",
    )
    if hasattr(exp, name)
)

# Function names (lower-case) that could read outside the datasets, touch the
# server, or stall it. Prefix matches catch families (pg_read_file, lo_import…).
_FORBIDDEN_FUNCTION_PREFIXES = ("pg_", "lo_", "dblink", "txid_", "has_", "xpath", "xml")
_FORBIDDEN_FUNCTIONS = {
    "current_setting", "set_config", "query_to_xml", "query_to_xml_and_xmlschema",
    "table_to_xml", "cursor_to_xml", "schema_to_xml", "database_to_xml",
    "query_to_xmlschema", "inet_server_addr", "inet_server_port", "inet_client_addr",
    "inet_client_port", "version", "current_user", "session_user", "current_schema",
    "current_schemas", "current_database", "current_catalog", "user",
    "format_type", "to_regclass", "to_regproc", "to_regtype", "row_security_active",
    "generate_series", "unnest", "json_populate_record", "jsonb_populate_record",
    "json_populate_recordset", "jsonb_populate_recordset", "convert_from",
    "dblink_exec", "sleep", "copy",
}


def _function_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name or "").lower()
    try:
        return (node.sql_name() or "").lower()
    except Exception:  # pragma: no cover - defensive
        return type(node).__name__.lower()


def check_sql(sql: str) -> exp.Expression:
    """Validate `sql`; return the parsed statement or raise QueryRejected."""
    if not isinstance(sql, str) or not sql.strip():
        raise QueryRejected("Empty query.")
    if len(sql) > MAX_SQL_LENGTH:
        raise QueryRejected(f"Query too long (max {MAX_SQL_LENGTH} characters).")

    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except sqlglot.errors.ParseError as e:
        raise QueryRejected(f"Could not parse the SQL: {str(e).splitlines()[0]}") from e

    if len(statements) != 1:
        raise QueryRejected("Send exactly one SELECT statement (no semicolon-separated statements).")
    stmt = statements[0]

    if not isinstance(stmt, exp.Query):
        raise QueryRejected("Only SELECT queries are allowed.")

    for node in stmt.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise QueryRejected(f"Not allowed in a read-only query: {type(node).__name__.upper()}.")

    # CTE names the query defines itself may be referenced like tables, but a
    # non-recursive CTE must not reference its own name: that would resolve to a
    # real relation of the same name (e.g. WITH users_user AS (SELECT * FROM users_user)).
    own_ctes: set[str] = set()
    for with_ in stmt.find_all(exp.With):
        recursive = bool(with_.args.get("recursive"))
        for cte in with_.expressions:
            alias = str(cte.alias_or_name).lower()
            if alias.startswith("pg_") or alias in {"information_schema"}:
                raise QueryRejected(f"CTE name '{alias}' is not allowed.")
            if not recursive and any(str(t.name).lower() == alias for t in cte.this.find_all(exp.Table)):
                raise QueryRejected(f"CTE '{alias}' can't reference a table with its own name.")
            own_ctes.add(alias)
    allowed_tables = DATASET_NAMES | own_ctes

    for table in stmt.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise QueryRejected("Table functions are not allowed; query bookings, payments, booking_history, enquiries or users.")
        if table.args.get("db") is not None or table.args.get("catalog") is not None:
            raise QueryRejected("Use the plain table names bookings, payments, booking_history, enquiries, users (no schema prefix).")
        name = str(table.name).lower()
        if name not in allowed_tables:
            raise QueryRejected(
                f"Unknown table '{table.name}'. Only bookings, payments, booking_history, enquiries and users can be queried."
            )

    for func in stmt.find_all(exp.Func):
        name = _function_name(func)
        if name in _FORBIDDEN_FUNCTIONS or name.startswith(_FORBIDDEN_FUNCTION_PREFIXES):
            raise QueryRejected(f"Function '{name}' is not allowed.")

    return stmt
