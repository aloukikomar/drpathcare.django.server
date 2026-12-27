"""
Run the DrPathCare MCP server for the Claude app.

  # Claude Desktop on this machine (stdio), always as one CRM user:
  python manage.py claude_connector --user <your CRM mobile>

  # Remote server for claude.ai web / mobile (OAuth: each person signs in with
  # CRM mobile + MPIN). Put it behind nginx at CLAUDE_CONNECTOR_PUBLIC_URL:
  python manage.py claude_connector --http --port 8020

Remote mode requires the read-only database role (MCP_DB_PASSWORD +
`manage.py claude_connector_dbsetup`); pass --allow-dev-mode only for local tests.
In stdio mode nothing may be printed to stdout (it is the MCP channel).
"""
from __future__ import annotations

import logging
import sys
from urllib.parse import urlparse

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from users.models import User


class Command(BaseCommand):
    help = "Run the read-only DrPathCare MCP server (Claude connector)."

    def add_arguments(self, parser):
        parser.add_argument("--user", help="stdio mode: CRM user (mobile or id) every call runs as")
        parser.add_argument("--http", action="store_true", help="Remote mode: streamable HTTP + OAuth sign-in")
        parser.add_argument("--host", default="127.0.0.1")
        parser.add_argument("--port", type=int, default=8020)
        parser.add_argument("--allow-dev-mode", action="store_true",
                            help="Allow --http without the read-only DB role (local testing only)")

    def handle(self, *args, **opts):
        logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
        from claude_connector.query import uses_readonly_role
        from claude_connector.server import build_server

        protection = "read-only database role" if uses_readonly_role() else "DEV MODE (checker only)"

        if not opts["http"]:
            if not opts["user"]:
                raise CommandError("stdio mode needs --user <mobile or id>.")
            ident = str(opts["user"]).strip()
            viewer = User.objects.select_related("role").filter(mobile=ident, is_active=True).first()
            if viewer is None and ident.isdigit():
                viewer = User.objects.select_related("role").filter(pk=int(ident), is_active=True).first()
            if viewer is None or viewer.role is None:
                raise CommandError("--user must be an active CRM staff user (mobile or id).")
            print(f"DrPathCare connector (stdio) as {viewer.full_name} ({viewer.role.name}); {protection}", file=sys.stderr)
            build_server(fixed_viewer=viewer).run("stdio")
            return

        if not uses_readonly_role() and not opts["allow_dev_mode"]:
            raise CommandError(
                "Remote mode needs the read-only DB role: set MCP_DB_PASSWORD in .env and run "
                "`python manage.py claude_connector_dbsetup` (or --allow-dev-mode for local tests)."
            )
        public_url = settings.CLAUDE_CONNECTOR_PUBLIC_URL.rstrip("/")
        public_host = urlparse(public_url).netloc

        from mcp.server.transport_security import TransportSecuritySettings

        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[public_host, f"{opts['host']}:{opts['port']}", f"localhost:{opts['port']}"],
            allowed_origins=[public_url, "https://claude.ai"],
        )
        print(f"DrPathCare connector (remote) at {public_url}/mcp; {protection}", file=sys.stderr)
        build_server(public_url=public_url).run(
            "streamable-http",
            host=opts["host"],
            port=opts["port"],
            streamable_http_path="/mcp",
            stateless_http=True,
            transport_security=security,
        )
