"""Run a checked query against the masked, visibility-filtered datasets."""
from __future__ import annotations

import datetime as dt
import logging
import uuid
from decimal import Decimal
from typing import Any

import json

from django.db import DatabaseError, close_old_connections, connection, connections, transaction

from claude_connector.datasets import dataset_ctes
from claude_connector.sql_guard import QueryRejected, check_sql

logger = logging.getLogger("claude_connector")

MAX_ROWS = 500
STATEMENT_TIMEOUT = "5s"
MAX_CELL_CHARS = 1000          # long text values are cut
MAX_RESULT_BYTES = 300_000     # whole JSON answer; rows beyond this are dropped


def uses_readonly_role() -> bool:
    """Production mode: DATABASES['mcp'] (read-only role over schema `mcp` views) is configured."""
    return "mcp" in connections.databases


def visible_user_ids(viewer) -> list[int] | None:
    """Same visibility rule as the CRM: None = everything (view-all roles)."""
    if getattr(viewer, "role", None) is None:
        return [viewer.id]  # never expected (connector users are staff) - see own data only
    return viewer.get_assigned_users


def _jsonable(v: Any) -> Any:
    if isinstance(v, str) and len(v) > MAX_CELL_CHARS:
        return v[:MAX_CELL_CHARS] + "…"
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, dt.timedelta):
        return str(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    return v


def run_query(viewer, sql: str) -> dict[str, Any]:
    """
    Returns {"columns": [...], "rows": [[...]], "row_count": n, "truncated": bool, "mode": ...}
    or raises QueryRejected (bad query) / RuntimeError (database error, with a
    message Claude can use to fix the query).
    """
    check_sql(sql)
    visible = visible_user_ids(viewer)
    body = sql.strip().rstrip(";").strip()

    if uses_readonly_role():
        # Views in schema `mcp`, read through the read-only role. Visibility is
        # passed to the views via the transaction-local setting mcp.visible_ids.
        conn = connections["mcp"]
        mode = "readonly_role"
        scope = "all" if visible is None else ",".join(str(int(i)) for i in visible)
        full_sql = f"SELECT * FROM (\n{body}\n) AS mcp_result LIMIT {MAX_ROWS + 1}"
        params: Any = None
        setup = [
            ("SET LOCAL search_path = mcp", None),
            ("SELECT set_config('mcp.visible_ids', %s, true)", [scope]),
        ]
    else:
        # Dev fallback (no read-only role configured): same SQL as CTEs.
        conn = connection
        mode = "dev_cte"
        prefix, params = dataset_ctes(visible)
        # Our CTE parameters use %(name)s placeholders, so a literal % in
        # Claude's SQL (e.g. LIKE '%abc%') must be escaped for the driver.
        full_sql = f"{prefix}\nSELECT * FROM (\n{body.replace('%', '%%')}\n) AS mcp_result LIMIT {MAX_ROWS + 1}"
        # Raw tables live in `public`; with it off the search path an
        # unqualified raw table name can't resolve even if the checker missed it.
        setup = [("SET LOCAL search_path = pg_catalog", None)]

    logger.info("claude_connector query by user %s (%s): %s", viewer.id, mode, " ".join(sql.split())[:1000])
    close_old_connections()
    try:
        with transaction.atomic(using=conn.alias):
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
                cur.execute("SET LOCAL lock_timeout = '1s'")
                cur.execute("SET LOCAL TIME ZONE 'Asia/Kolkata'")
                for stmt, args in setup:
                    cur.execute(stmt, args)
                if params is None:
                    cur.execute(full_sql)
                else:
                    cur.execute(full_sql, params)
                columns = [c.name for c in cur.description]
                rows = cur.fetchmany(MAX_ROWS + 1)
    except DatabaseError as e:
        msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        if "statement timeout" in msg or "canceling statement" in msg:
            msg = f"Query took longer than {STATEMENT_TIMEOUT}; simplify it or add filters."
        elif "permission denied" in msg:
            msg = "Permission denied: only bookings, payments, booking_history, enquiries and users can be read."
        raise RuntimeError(f"Database error: {msg}") from e
    finally:
        close_old_connections()

    truncated = len(rows) > MAX_ROWS
    out_rows: list[list[Any]] = []
    size = 0
    for r in rows[:MAX_ROWS]:
        row = [_jsonable(v) for v in r]
        size += len(json.dumps(row, default=str))
        if size > MAX_RESULT_BYTES:
            truncated = True
            break
        out_rows.append(row)
    return {
        "columns": columns,
        "rows": out_rows,
        "row_count": len(out_rows),
        "truncated": truncated,
        "mode": mode,
    }


def booking_metrics(viewer, date_from: str | None, date_to: str | None) -> dict[str, Any]:
    """Headline numbers from the CRM dashboard endpoint itself (same formulas)."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    from bookings.apis.dashboard import DashboardAPIView

    params = {}
    if date_from and date_to:
        dt.date.fromisoformat(date_from)
        dt.date.fromisoformat(date_to)
        params = {"date_from": date_from, "date_to": date_to}
    close_old_connections()
    try:
        request = APIRequestFactory().get("/api/crm/dashboard/", params)
        force_authenticate(request, user=viewer)
        response = DashboardAPIView.as_view()(request)
        data = response.data
    finally:
        close_old_connections()
    if response.status_code != 200:
        raise RuntimeError(f"Dashboard returned {response.status_code}: {data}")
    return {
        "date_range": params or "all time",
        "date_rule": "bookings created OR scheduled in the range (same as the CRM dashboard)",
        "total_bookings": data.get("total_bookings"),
        "by_status": data.get("booking_status_pie"),
        "revenue_completed": data.get("revenue", {}).get("completed"),
        "revenue_potential": data.get("revenue", {}).get("potential"),
        "pending_enquiries": data.get("pending_enquiries"),
        "viewing": (data.get("filter") or {}).get("label"),
    }


__all__ = ["run_query", "booking_metrics", "QueryRejected", "MAX_ROWS"]
