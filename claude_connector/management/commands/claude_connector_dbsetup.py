"""
One-time (idempotent) database setup for the Claude connector:

  python manage.py claude_connector_dbsetup

Creates/updates the login role named by MCP_DB_USER (default `mcp_reader`)
with the password MCP_DB_PASSWORD from .env, and gives it read access to the
five views in schema `mcp` and nothing else:

  - LOGIN, NOSUPERUSER, NOCREATEDB, NOCREATEROLE, NOINHERIT, CONNECTION LIMIT 10
  - default_transaction_read_only = on, statement_timeout = 5s,
    idle_in_transaction_session_timeout = 30s, search_path = mcp
  - USAGE on schema mcp + SELECT on mcp.bookings / payments / booking_history / enquiries / users
  - no grants on any public.* table (the views read them as their owner)

Run after `migrate` (which creates the views). Re-run any time; it re-applies
the same settings and re-grants.
"""
from __future__ import annotations

import os
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

VIEWS = ("mcp.bookings", "mcp.payments", "mcp.booking_history", "mcp.enquiries", "mcp.users")


class Command(BaseCommand):
    help = "Create/update the read-only database role used by the Claude connector."

    def handle(self, *args, **opts):
        role = os.getenv("MCP_DB_USER", "mcp_reader")
        password = os.getenv("MCP_DB_PASSWORD", "")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{2,62}", role):
            raise CommandError("MCP_DB_USER must be a simple lower-case identifier.")
        if len(password) < 24:
            raise CommandError("Set MCP_DB_PASSWORD in .env (at least 24 random characters).")

        with connection.cursor() as cur:
            cur.execute("SELECT " + ", ".join(f"to_regclass('{v}')" for v in VIEWS))
            if any(v is None for v in cur.fetchone()):
                raise CommandError("Views missing - run `python manage.py migrate claude_connector` first.")

            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [role])
            exists = cur.fetchone() is not None
            verb = "ALTER" if exists else "CREATE"
            # Identifiers can't be parameters; `role` is validated above. The
            # password is passed through quote_literal on the server side.
            cur.execute("SELECT quote_literal(%s)", [password])
            pw_literal = cur.fetchone()[0]
            cur.execute(
                f"{verb} ROLE {role} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                f"NOINHERIT NOREPLICATION CONNECTION LIMIT 10 PASSWORD {pw_literal}"
            )
            for setting in (
                "default_transaction_read_only = on",
                "statement_timeout = '5s'",
                "idle_in_transaction_session_timeout = '30s'",
                "search_path = mcp",
            ):
                cur.execute(f"ALTER ROLE {role} SET {setting}")

            cur.execute("SELECT current_database()")
            db = cur.fetchone()[0]
            cur.execute(f'GRANT CONNECT ON DATABASE "{db}" TO {role}')
            cur.execute(f"GRANT USAGE ON SCHEMA mcp TO {role}")
            cur.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA mcp FROM {role}")
            for view in VIEWS:
                cur.execute(f"GRANT SELECT ON {view} TO {role}")
            # Belt and braces: no direct table access in public, and no creating objects there.
            cur.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}")
            cur.execute(f"REVOKE CREATE ON SCHEMA public FROM {role}")

        self.stdout.write(self.style.SUCCESS(
            f"{'Updated' if exists else 'Created'} read-only role '{role}' with SELECT on {', '.join(VIEWS)} only."
        ))
        self.stdout.write("Restart the connector so it uses the role (DATABASES['mcp'] is enabled by MCP_DB_PASSWORD).")
