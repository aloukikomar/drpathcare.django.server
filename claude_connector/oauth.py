"""
OAuth 2.1 authorization server for the Claude connector (claude.ai custom
connectors use dynamic client registration + PKCE).

Flow: Claude registers a client -> sends the user to /authorize -> we redirect
to our /login page -> the user signs in with CRM mobile + MPIN -> we redirect
back to Claude with a one-time code -> Claude exchanges it (with its PKCE
verifier) for an access token (1 h) + refresh token (30 days, rotated on use).

Login protection: max 5 wrong MPINs per mobile per 15 min (then locked),
max 20 attempts per IP per 15 min, pending logins expire after 10 min, codes
after 5 min and are single-use. Only active CRM staff can connect, optionally
limited to CLAUDE_CONNECTOR_ALLOWED_ROLES.
"""
from __future__ import annotations

import html
import os
import secrets
from datetime import timedelta
from urllib.parse import parse_qs

from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.db import close_old_connections, transaction
from django.utils import timezone
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from claude_connector.models import (
    McpAuthorizationCode,
    McpClient,
    McpPendingAuthorization,
    McpToken,
    token_hash,
)

SCOPE = "read"
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
CODE_TTL = timedelta(minutes=5)
PENDING_TTL = timedelta(minutes=10)
MOBILE_MAX_FAILS = 5
IP_MAX_ATTEMPTS = 20
LOCK_WINDOW = 15 * 60  # seconds


def _allowed_roles() -> set[str] | None:
    raw = os.getenv("CLAUDE_CONNECTOR_ALLOWED_ROLES", "").strip()
    return {r.strip() for r in raw.split(",") if r.strip()} or None


def _db(fn):
    """Run a sync ORM function from async code with fresh connections."""

    def wrapped(*a, **kw):
        close_old_connections()
        try:
            return fn(*a, **kw)
        finally:
            close_old_connections()

    return sync_to_async(wrapped, thread_sensitive=True)


def _issue_tokens(client_id: str, user_id: int, scopes: list[str], resource: str) -> OAuthToken:
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(40)
    now = timezone.now()
    McpToken.objects.create(
        access_hash=token_hash(access),
        refresh_hash=token_hash(refresh),
        client_id=client_id,
        user_id=user_id,
        scopes=scopes,
        resource=resource or "",
        access_expires_at=now + ACCESS_TTL,
        refresh_expires_at=now + REFRESH_TTL,
    )
    return OAuthToken(
        access_token=access,
        expires_in=int(ACCESS_TTL.total_seconds()),
        scope=" ".join(scopes),
        refresh_token=refresh,
    )


def _user_can_connect(user) -> bool:
    if user is None or not user.is_active or user.role is None:
        return False
    roles = _allowed_roles()
    return roles is None or user.role.name in roles


class DrPathCareOAuthProvider:
    """Implements mcp.server.auth.provider.OAuthAuthorizationServerProvider on Django models."""

    def __init__(self, public_url: str):
        self.public_url = public_url.rstrip("/")

    # ---- clients (dynamic registration) ----
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        def load():
            c = McpClient.objects.filter(client_id=client_id).first()
            return OAuthClientInformationFull.model_validate(c.info) if c else None

        return await _db(load)()

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        def save():
            McpClient.objects.update_or_create(
                client_id=client_info.client_id,
                defaults={
                    "client_name": (client_info.client_name or "")[:200],
                    "info": client_info.model_dump(mode="json", exclude_none=True),
                },
            )

        await _db(save)()

    # ---- authorization ----
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        request_id = secrets.token_urlsafe(32)

        def save():
            McpPendingAuthorization.objects.filter(expires_at__lt=timezone.now()).delete()
            McpPendingAuthorization.objects.create(
                request_id=request_id,
                client_id=client.client_id,
                params=params.model_dump(mode="json"),
                expires_at=timezone.now() + PENDING_TTL,
            )

        await _db(save)()
        return f"{self.public_url}/login?req={request_id}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        def load():
            row = McpAuthorizationCode.objects.filter(
                code_hash=token_hash(authorization_code), client_id=client.client_id, used_at__isnull=True
            ).first()
            if row is None or row.expires_at < timezone.now():
                return None
            return AuthorizationCode(
                code=authorization_code,
                scopes=row.scopes,
                expires_at=row.expires_at.timestamp(),
                client_id=row.client_id,
                code_challenge=row.code_challenge,
                redirect_uri=row.redirect_uri,
                redirect_uri_provided_explicitly=row.redirect_uri_provided_explicitly,
                resource=row.resource or None,
                subject=str(row.user_id),
            )

        return await _db(load)()

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code) -> OAuthToken:
        def exchange():
            with transaction.atomic():
                used = McpAuthorizationCode.objects.filter(
                    code_hash=token_hash(authorization_code.code), used_at__isnull=True
                ).update(used_at=timezone.now())
                if used != 1:
                    raise TokenError(error="invalid_grant", error_description="Authorization code already used")
                row = McpAuthorizationCode.objects.select_related("user__role").get(
                    code_hash=token_hash(authorization_code.code)
                )
                if not _user_can_connect(row.user):
                    raise TokenError(error="invalid_grant", error_description="User can no longer connect")
                return _issue_tokens(client.client_id, row.user_id, row.scopes or [SCOPE], row.resource)

        return await _db(exchange)()

    # ---- refresh ----
    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        def load():
            row = McpToken.objects.filter(
                refresh_hash=token_hash(refresh_token), client_id=client.client_id, revoked_at__isnull=True
            ).first()
            if row is None or row.refresh_expires_at < timezone.now():
                return None
            return RefreshToken(
                token=refresh_token,
                client_id=row.client_id,
                scopes=row.scopes,
                expires_at=int(row.refresh_expires_at.timestamp()),
                resource=row.resource or None,
                subject=str(row.user_id),
            )

        return await _db(load)()

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token, scopes: list[str]) -> OAuthToken:
        def exchange():
            with transaction.atomic():
                row = (
                    # of=("self",): lock only the token row. Locking all joined rows fails,
                    # because user.role is a nullable FK -> LEFT JOIN ("FOR UPDATE cannot be
                    # applied to the nullable side of an outer join").
                    McpToken.objects.select_for_update(of=("self",))
                    .select_related("user__role")
                    .filter(refresh_hash=token_hash(refresh_token.token), revoked_at__isnull=True)
                    .first()
                )
                if row is None:
                    raise TokenError(error="invalid_grant", error_description="Refresh token not valid")
                if not _user_can_connect(row.user):
                    raise TokenError(error="invalid_grant", error_description="User can no longer connect")
                row.revoked_at = timezone.now()  # rotation: old pair stops working
                row.save(update_fields=["revoked_at"])
                granted = [s for s in (scopes or row.scopes) if s in row.scopes] or row.scopes
                return _issue_tokens(client.client_id, row.user_id, granted, row.resource)

        return await _db(exchange)()

    # ---- access tokens ----
    async def load_access_token(self, token: str) -> AccessToken | None:
        def load():
            row = (
                McpToken.objects.select_related("user__role")
                .filter(access_hash=token_hash(token), revoked_at__isnull=True)
                .first()
            )
            now = timezone.now()
            if row is None or row.access_expires_at < now or not _user_can_connect(row.user):
                return None
            if row.last_used_at is None or (now - row.last_used_at).total_seconds() > 60:
                McpToken.objects.filter(pk=row.pk).update(last_used_at=now)
            return AccessToken(
                token=token,
                client_id=row.client_id,
                scopes=row.scopes,
                expires_at=int(row.access_expires_at.timestamp()),
                resource=row.resource or None,
                subject=str(row.user_id),
            )

        return await _db(load)()

    async def revoke_token(self, token) -> None:
        def revoke():
            h = token_hash(token.token)
            McpToken.objects.filter(revoked_at__isnull=True).filter(
                access_hash=h
            ).update(revoked_at=timezone.now())
            McpToken.objects.filter(revoked_at__isnull=True).filter(
                refresh_hash=h
            ).update(revoked_at=timezone.now())

        await _db(revoke)()

    async def exchange_identity_assertion(self, *args, **kwargs):
        raise TokenError(error="unsupported_grant_type", error_description="Not supported")


# ---------------------------------------------------------------------------
# Login page (custom routes on the MCP app)
# ---------------------------------------------------------------------------

def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https:; frame-ancestors 'none'",
}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
 body{{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f6f7fb;color:#111827}}
 .card{{max-width:380px;margin:8vh auto;background:#fff;border:1px solid #e5e7eb;border-radius:14px;padding:28px;box-shadow:0 8px 30px rgba(0,0,0,.06)}}
 h1{{font-size:20px;margin:0 0 6px}} p{{color:#4b5563;font-size:14px;line-height:1.5}}
 label{{display:block;font-size:13px;font-weight:600;margin:14px 0 6px}}
 input{{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #d1d5db;border-radius:8px;font-size:15px}}
 .row{{display:flex;gap:10px;margin-top:20px}}
 button{{flex:1;padding:11px;border-radius:8px;border:0;font-size:15px;font-weight:600;cursor:pointer}}
 .primary{{background:#635bff;color:#fff}} .ghost{{background:#f3f4f6;color:#374151}}
 .err{{background:#fef2f2;color:#b91c1c;border:1px solid #fecaca;border-radius:8px;padding:10px;font-size:13px;margin-top:12px}}
 .note{{font-size:12px;color:#6b7280;margin-top:16px}}
</style></head><body><div class="card">{body}</div></body></html>"""
    return HTMLResponse(doc, status_code=status, headers=_SECURITY_HEADERS)


def _login_form(req_id: str, client_name: str, error: str = "", mobile: str = "") -> str:
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return f"""
<h1>Connect Claude to DrPathCare</h1>
<p><b>{html.escape(client_name or 'Claude')}</b> is asking for <b>read-only</b> access to bookings,
payments, enquiries and users, as you. It will see what you can see in the CRM, with customers'
names, numbers and emails masked.</p>
{err}
<form method="post" action="login" autocomplete="off">
  <input type="hidden" name="req" value="{html.escape(req_id)}">
  <label for="mobile">CRM mobile number</label>
  <input id="mobile" name="mobile" inputmode="numeric" pattern="[0-9]{{10}}" maxlength="10" required value="{html.escape(mobile)}">
  <label for="mpin">MPIN</label>
  <input id="mpin" name="mpin" type="password" inputmode="numeric" maxlength="6" required>
  <div class="row">
    <button class="ghost" type="submit" name="action" value="deny" formnovalidate>Cancel</button>
    <button class="primary" type="submit" name="action" value="allow">Allow</button>
  </div>
</form>
<p class="note">You can disconnect any time from Claude's connector settings; an admin can also revoke access.</p>"""


def _load_pending(req_id: str):
    row = McpPendingAuthorization.objects.select_related("client").filter(request_id=req_id).first()
    if row is None or row.expires_at < timezone.now():
        return None
    return row


def _verify_login(mobile: str, mpin: str):
    from users.models import User

    user = User.objects.select_related("role").filter(mobile=mobile, is_active=True).first()
    if user is None or not user.mpin or not mpin.isdigit() or int(mpin) != int(user.mpin):
        return None, "Wrong mobile number or MPIN."
    if not _user_can_connect(user):
        return None, "Your account isn't allowed to connect Claude. Ask an admin."
    return user, ""


def _create_code(pending, user) -> str:
    params = pending.params
    code = secrets.token_urlsafe(32)
    with transaction.atomic():
        McpAuthorizationCode.objects.create(
            code_hash=token_hash(code),
            client_id=pending.client_id,
            user=user,
            scopes=params.get("scopes") or [SCOPE],
            code_challenge=params["code_challenge"],
            redirect_uri=str(params["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(params.get("redirect_uri_provided_explicitly", True)),
            resource=params.get("resource") or "",
            expires_at=timezone.now() + CODE_TTL,
        )
        McpPendingAuthorization.objects.filter(pk=pending.pk).delete()
    return code


def _rate_limited(ip: str, mobile: str) -> str:
    if cache.get(f"mcp_login_lock:{mobile}"):
        return "Too many wrong attempts for this number. Try again in 15 minutes."
    key = f"mcp_login_ip:{ip}"
    n = cache.get(key, 0)
    if n >= IP_MAX_ATTEMPTS:
        return "Too many attempts from this network. Try again in 15 minutes."
    cache.set(key, n + 1, LOCK_WINDOW)
    return ""


def _record_failure(mobile: str) -> None:
    key = f"mcp_login_fail:{mobile}"
    n = cache.get(key, 0) + 1
    cache.set(key, n, LOCK_WINDOW)
    if n >= MOBILE_MAX_FAILS:
        cache.set(f"mcp_login_lock:{mobile}", 1, LOCK_WINDOW)


def register_login_routes(server) -> None:
    @server.custom_route("/login", methods=["GET"])
    async def login_get(request: Request) -> Response:
        req_id = request.query_params.get("req", "")
        pending = await _db(_load_pending)(req_id)
        if pending is None:
            return _page("Link expired", "<h1>This sign-in link has expired</h1><p>Go back to Claude and connect again.</p>", 400)
        return _page("Connect Claude", _login_form(req_id, pending.client.client_name))

    @server.custom_route("/login", methods=["POST"])
    async def login_post(request: Request) -> Response:
        raw = (await request.body())[:4096].decode("utf-8", "replace")
        form = {k: v[0] for k, v in parse_qs(raw).items()}
        req_id = form.get("req", "")
        mobile = "".join(ch for ch in form.get("mobile", "") if ch.isdigit())[:15]
        mpin = form.get("mpin", "")
        pending = await _db(_load_pending)(req_id)
        if pending is None:
            return _page("Link expired", "<h1>This sign-in link has expired</h1><p>Go back to Claude and connect again.</p>", 400)

        params = pending.params
        redirect_uri = str(params["redirect_uri"])
        state = params.get("state")

        if form.get("action") == "deny":
            await _db(lambda: McpPendingAuthorization.objects.filter(pk=pending.pk).delete())()
            return RedirectResponse(construct_redirect_uri(redirect_uri, error="access_denied", state=state), 302)

        limited = await _db(_rate_limited)(_client_ip(request), mobile or "-")
        if limited:
            return _page("Connect Claude", _login_form(req_id, pending.client.client_name, limited, mobile), 429)

        user, error = await _db(_verify_login)(mobile, mpin)
        if user is None:
            await _db(_record_failure)(mobile or "-")
            return _page("Connect Claude", _login_form(req_id, pending.client.client_name, error, mobile), 401)

        await _db(lambda: cache.delete(f"mcp_login_fail:{mobile}"))()
        code = await _db(_create_code)(pending, user)
        return RedirectResponse(construct_redirect_uri(redirect_uri, code=code, state=state), 302)


__all__ = ["DrPathCareOAuthProvider", "register_login_routes", "SCOPE"]

