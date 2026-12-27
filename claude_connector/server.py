"""
DrPathCare MCP server: lets the Claude app answer questions about bookings,
payments, enquiries and users, read-only; customers' details masked.

Tools (all read-only):
  describe_data    - plain-English description of the four tables
  run_query        - one PostgreSQL SELECT over bookings / payments / booking_history / enquiries / users
  booking_metrics  - headline numbers computed by the CRM dashboard itself
  whoami           - which CRM user / visibility this connection uses

Who is asking:
  - Remote (claude.ai web/mobile): OAuth. Each person signs in with their CRM
    mobile + MPIN and every call runs as them (see oauth.py).
  - Local (Claude Desktop, stdio): one fixed CRM user given on the command line.

Every call: rate limited per user, executed read-only (query.py), audit-logged
(McpAuditLog, visible in Django admin).
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable

import anyio
from django.core.cache import cache
from django.db import close_old_connections
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from claude_connector import query as q
from claude_connector.datasets import DESCRIPTION
from claude_connector.models import McpAuditLog
from claude_connector.sql_guard import QueryRejected

logger = logging.getLogger("claude_connector")

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

PER_MINUTE = int(os.getenv("CLAUDE_CONNECTOR_PER_MINUTE", "30"))
PER_DAY = int(os.getenv("CLAUDE_CONNECTOR_PER_DAY", "1000"))

INSTRUCTIONS = """You are connected to DrPathCare's lab-booking CRM (India, amounts in ₹, times in IST).
Use booking_metrics for headline numbers (bookings by status, completed/potential revenue,
pending enquiries) so they match the CRM dashboard. For anything else, call describe_data
once, then run_query with a single PostgreSQL SELECT over the tables bookings, payments, booking_history,
enquiries, users. Customer names, mobiles and emails are masked; never try to unmask them. When you
report a number, say which date rule you used (created_date vs scheduled_date)."""


class _Denied(Exception):
    pass


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _rate_limit(user_id: int) -> str:
    minute_key = f"mcp_rl_min:{user_id}:{int(time.time() // 60)}"
    day_key = f"mcp_rl_day:{user_id}:{time.strftime('%Y%m%d')}"
    per_min = cache.get(minute_key, 0) + 1
    per_day = cache.get(day_key, 0) + 1
    cache.set(minute_key, per_min, 120)
    cache.set(day_key, per_day, 26 * 3600)
    if per_min > PER_MINUTE:
        return f"Rate limit: max {PER_MINUTE} requests per minute. Wait a moment and try again."
    if per_day > PER_DAY:
        return f"Daily limit of {PER_DAY} requests reached."
    return ""


def build_server(*, fixed_viewer=None, public_url: str | None = None) -> MCPServer:
    """
    fixed_viewer: CRM user every call runs as (stdio / Claude Desktop).
    public_url:   enable OAuth + remote mode; every call runs as the signed-in user.
    """
    auth_kwargs: dict[str, Any] = {}
    if public_url:
        from claude_connector.oauth import SCOPE, DrPathCareOAuthProvider

        base = public_url.rstrip("/")
        auth_kwargs = {
            "auth_server_provider": DrPathCareOAuthProvider(base),
            "auth": AuthSettings(
                issuer_url=base,
                resource_server_url=f"{base}/mcp",
                client_registration_options=ClientRegistrationOptions(
                    enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
                ),
                revocation_options=RevocationOptions(enabled=True),
                required_scopes=[SCOPE],
            ),
        }

    server = MCPServer(
        name="drpathcare",
        title="DrPathCare CRM (read-only)",
        description="Read-only access to DrPathCare bookings (with their status/payment history), payments, enquiries and users.",
        instructions=INSTRUCTIONS,
        version="1.0.0",
        **auth_kwargs,
    )

    if public_url:
        from claude_connector.oauth import register_login_routes

        register_login_routes(server)

    def resolve_viewer(token):
        """Runs in the worker thread. Fixed user, or the user behind the OAuth token
        (read in the async handler and passed in explicitly)."""
        if fixed_viewer is not None:
            return fixed_viewer, ""
        if token is None or not token.subject:
            raise _Denied("Not signed in.")
        from users.models import User

        user = User.objects.select_related("role").filter(pk=int(token.subject), is_active=True).first()
        if user is None or user.role is None:
            raise _Denied("This account can't use the connector.")
        return user, token.client_id

    def call(token, tool: str, arguments: dict[str, Any], work: Callable[[Any], dict[str, Any]], sql: str = "") -> str:
        """Common wrapper (worker thread): who -> rate limit -> run -> audit."""
        close_old_connections()
        started = time.monotonic()
        user = None
        client_id = ""
        status, error, rows = "ok", "", None
        try:
            user, client_id = resolve_viewer(token)
            limited = _rate_limit(user.id)
            if limited:
                status, error = "rate_limited", limited
                return _dump({"error": limited})
            result = work(user)
            rows = result.get("row_count") if isinstance(result, dict) else None
            return _dump(result)
        except _Denied as e:
            status, error = "denied", str(e)
            return _dump({"error": str(e)})
        except QueryRejected as e:
            status, error = "rejected", str(e)
            return _dump({"error": f"Query rejected: {e}"})
        except (RuntimeError, ValueError) as e:
            status, error = "error", str(e)
            return _dump({"error": str(e)})
        finally:
            try:
                McpAuditLog.objects.create(
                    user=user,
                    client_id=client_id[:100],
                    tool=tool,
                    sql=sql[:10000],
                    arguments={k: v for k, v in arguments.items() if k != "sql"},
                    status=status,
                    row_count=rows,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    error=error[:2000],
                )
            except Exception:  # never fail the answer because logging failed
                logger.exception("claude_connector: could not write audit log")
            close_old_connections()

    async def in_thread(fn: Callable[[Any], str]) -> str:
        # Read the OAuth identity here (request context), then do the DB work in a thread.
        token = get_access_token()
        return await anyio.to_thread.run_sync(lambda: fn(token))

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def describe_data() -> str:
        """Describe the tables you can query (bookings, payments, booking_history, enquiries, users), their columns,
        status values and business rules. Call this before writing your first query."""
        return DESCRIPTION.strip()

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def run_query(sql: str) -> str:
        """Run ONE read-only PostgreSQL SELECT over the tables bookings, payments, booking_history,
        enquiries and users (see describe_data). Max 500 rows, 5-second limit. Returns JSON with
        columns, rows, row_count and truncated. Prefer aggregates (COUNT/SUM/GROUP BY)
        over listing many rows."""
        return await in_thread(lambda tok: call(tok, "run_query", {}, lambda u: q.run_query(u, sql), sql=sql))

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def booking_metrics(date_from: str = "", date_to: str = "") -> str:
        """Headline CRM numbers for a date range (YYYY-MM-DD, IST), computed exactly like the
        CRM dashboard: total bookings, bookings by status, completed and potential revenue,
        pending enquiries. Leave both dates empty for all time. Bookings count if they were
        created OR scheduled in the range."""
        args = {"date_from": date_from, "date_to": date_to}

        def work(u):
            try:
                return q.booking_metrics(u, date_from or None, date_to or None)
            except ValueError as e:
                raise ValueError("Dates must be YYYY-MM-DD (e.g. 2026-12-06).") from e

        return await in_thread(lambda tok: call(tok, "booking_metrics", args, work))

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def whoami() -> str:
        """Which CRM user this connection uses and what data it can see."""

        def work(u):
            role = u.role.name if u.role else "Customer"
            scope = "all bookings" if q.visible_user_ids(u) is None else "own and team's bookings only"
            mode = "read-only database role" if q.uses_readonly_role() else "development mode"
            return {"name": u.full_name, "role": role, "visibility": scope, "protection": mode}

        return await in_thread(lambda tok: call(tok, "whoami", {}, work))

    return server
