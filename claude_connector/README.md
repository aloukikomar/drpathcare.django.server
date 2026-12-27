# DrPathCare Claude connector (MCP)

Lets the Claude app (desktop, web, mobile) answer questions about **bookings,
payments, enquiries and users**, read-only. Each person sees exactly what they
see in the CRM. Customers (users without a CRM role) have their name, mobile and
email masked everywhere; staff details are shown.

## Tools
| Tool | What it does |
|---|---|
| `describe_data` | Plain-English description of the 4 tables, status values, business rules |
| `run_query` | One PostgreSQL `SELECT` over `bookings`, `payments`, `enquiries`, `users` |
| `booking_metrics` | Headline numbers computed by the CRM dashboard itself |
| `whoami` | Signed-in user, visibility, protection mode |

## Protection layers
1. **Read-only database role** (`claude_connector_dbsetup`): `SELECT` on the four views in
   schema `mcp` only; no access to any table; read-only by default; 5 s limit;
   `search_path = mcp`; max 10 connections.
2. **Security-barrier views** (migration `0002_mcp_views`): `bookings`, `payments`,
   `enquiries`, `users`; customer masking (`U*** G***`, `98xxxxx271`, `j***@gmail.com`),
   IST dates, rows limited by `mcp.visible_ids` (fail closed if unset).
3. **Visibility** = the CRM's own rule: all for view-all roles, else own + team. `users` =
   own team + the customers of bookings you can see (staff who booked for themselves
   appear as staff, unmasked).
4. **SQL checker** (`sql_guard.py`): one SELECT; only the 4 tables; no schema prefixes,
   system tables, table functions, writes, `SELECT INTO`, locks, `query_to_xml`,
   `dblink`, `pg_*`, `current_setting`, self-named CTEs…
5. **Runner** (`query.py`): READ ONLY transaction, 5 s timeout, 500 rows, 300 KB per
   answer, long text cut at 1000 chars, IST time zone.
6. **Sign-in** (`oauth.py`, remote mode): OAuth 2.1 + PKCE; CRM mobile + MPIN; 5 wrong
   MPINs per number -> 15 min lock; 20 attempts per IP per 15 min; single-use 5-min
   codes; 1 h access tokens; 30-day refresh tokens rotated on use; tokens stored hashed.
   Optional `CLAUDE_CONNECTOR_ALLOWED_ROLES=Admin,Manager` limits who can connect.
7. **Rate limits** per user: 30 calls/min, 1000/day (`CLAUDE_CONNECTOR_PER_MINUTE/_PER_DAY`).
8. **Audit log**: every call (who, tool, SQL, rows, ms, ok/rejected/error/limited) in
   Django admin -> Claude connector -> Mcp audit logs. Revoke access: admin ->
   Mcp tokens -> "Revoke Claude access".

Without the read-only role (local dev), layers 4-5 still apply (datasets as CTEs);
`whoami` reports "development mode". Remote mode refuses to start without the role.

## Setup (once per database)
```bash
# .env (local and server): a long random password for the read-only role
MCP_DB_PASSWORD=<40+ random chars>
CLAUDE_CONNECTOR_PUBLIC_URL=https://be.drpathcare.com

python manage.py migrate claude_connector       # 5 tables + schema mcp + 4 views
python manage.py claude_connector_dbsetup       # creates/updates role mcp_reader
```

## Claude Desktop (this Mac)
`~/Library/Application Support/Claude/claude_desktop_config.json` -> `mcpServers`:
```json
"drpathcare": {
  "command": "/Users/aloukikomar/Desktop/work/DrPathLab/drpathcare.django.server/.venv/bin/python",
  "args": ["/Users/aloukikomar/Desktop/work/DrPathLab/drpathcare.django.server/manage.py",
           "claude_connector", "--user", "<your CRM mobile>"]
}
```

## Remote (claude.ai web, desktop, mobile) - on be.drpathcare.com
Same server, same code and .env as the Django API; the connector is a second
process (it's an async streaming server, Django runs separately) that nginx
exposes on the existing domain at /mcp (+ its sign-in paths). No new DNS/cert.
1. `.env`: `CLAUDE_CONNECTOR_PUBLIC_URL=https://be.drpathcare.com` (+ `MCP_DB_PASSWORD`).
2. `deploy/drpathcare-mcp.service` -> `/etc/systemd/system/`, then
   `sudo systemctl enable --now drpathcare-mcp`.
3. Paste `deploy/nginx-be.drpathcare.com-mcp.conf` into the existing HTTPS server block
   for be.drpathcare.com, `sudo nginx -t && sudo systemctl reload nginx`.
4. In Claude: Settings -> Connectors -> Add custom connector -> `https://be.drpathcare.com/mcp`
   -> sign in with CRM mobile + MPIN. (Free plan: 1 custom connector per account.)
