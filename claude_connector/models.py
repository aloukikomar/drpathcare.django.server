"""
Claude connector storage: OAuth clients/codes/tokens (for claude.ai custom
connectors) and an audit log of every tool call.

Authorization codes and access/refresh tokens are stored only as SHA-256
hashes; the plain values exist only in the client's hands.
"""
from __future__ import annotations

import hashlib

from django.conf import settings
from django.db import models


def token_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class McpClient(models.Model):
    """An OAuth client registered via dynamic client registration (e.g. claude.ai)."""

    client_id = models.CharField(max_length=100, primary_key=True)
    client_name = models.CharField(max_length=200, blank=True, default="")
    # RFC 7591 client information. Includes the client secret if one was issued:
    # the SDK compares it directly. Logins are still protected by PKCE + the
    # user's MPIN; a client secret alone grants nothing.
    info = models.JSONField(help_text="Full RFC 7591 client information")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.client_name or 'client'} ({self.client_id})"


class McpPendingAuthorization(models.Model):
    """An /authorize request waiting for the user to log in on our login page."""

    request_id = models.CharField(max_length=64, primary_key=True)
    client = models.ForeignKey(McpClient, on_delete=models.CASCADE)
    params = models.JSONField(help_text="AuthorizationParams (state, scopes, PKCE challenge, redirect_uri…)")
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)


class McpAuthorizationCode(models.Model):
    code_hash = models.CharField(max_length=64, primary_key=True)
    client = models.ForeignKey(McpClient, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    scopes = models.JSONField(default=list)
    code_challenge = models.CharField(max_length=200)
    redirect_uri = models.TextField()
    redirect_uri_provided_explicitly = models.BooleanField(default=True)
    resource = models.TextField(blank=True, default="")
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class McpToken(models.Model):
    """An access token + its refresh token (rotated together)."""

    access_hash = models.CharField(max_length=64, unique=True)
    refresh_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(McpClient, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mcp_tokens")
    scopes = models.JSONField(default=list)
    resource = models.TextField(blank=True, default="")
    access_expires_at = models.DateTimeField()
    refresh_expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["user", "revoked_at"])]

    def __str__(self):
        state = "revoked" if self.revoked_at else "active"
        return f"Claude access for user {self.user_id} ({state})"


class McpAuditLog(models.Model):
    STATUS_CHOICES = [
        ("ok", "OK"),
        ("rejected", "Rejected by checker"),
        ("error", "Database error"),
        ("rate_limited", "Rate limited"),
        ("denied", "Not allowed"),
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    client_id = models.CharField(max_length=100, blank=True, default="")
    tool = models.CharField(max_length=50)
    sql = models.TextField(blank=True, default="")
    arguments = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    row_count = models.IntegerField(null=True, blank=True)
    duration_ms = models.IntegerField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "-created_at"])]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.tool} {self.status}"
