from django.apps import AppConfig


class ClaudeConnectorConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "claude_connector"
    verbose_name = "Claude connector (MCP, read-only)"
