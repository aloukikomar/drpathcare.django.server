from django.db import models


class ContentManager(models.Model):
    MEDIA_TYPES = [
        ("image", "Image"),
        ("video", "Video"),
        ("pdf", "PDF"),
        ("other", "Other"),
    ]

    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    file_url = models.URLField(max_length=1024, blank=True, null=True)
    media_type = models.CharField(max_length=20, choices=MEDIA_TYPES, default="image")
    tags = models.JSONField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.title


class MobileAppVersion(models.Model):
    """One row per (platform, environment), edited in Django admin. Drives the update
    prompt in the mobile CRM app, served by GET /api/app/version/?platform=&env=.
    No row / 0 = no prompt."""

    PLATFORM_ANDROID = "android"
    PLATFORM_IOS = "ios"
    PLATFORMS = [(PLATFORM_ANDROID, "Android"), (PLATFORM_IOS, "iOS")]

    ENV_PROD = "prod"
    ENV_DEV = "dev"
    ENVIRONMENTS = [(ENV_PROD, "Production"), (ENV_DEV, "Development")]

    DEFAULT_UPDATE_URLS = {
        PLATFORM_ANDROID: "https://play.google.com/store/apps/details?id=app.rork.drpathcare_crm",
    }

    platform = models.CharField(max_length=10, choices=PLATFORMS)
    environment = models.CharField(max_length=10, choices=ENVIRONMENTS, default=ENV_PROD)
    latest_version_code = models.PositiveIntegerField(
        default=0,
        help_text="Newest build number released (Android versionCode / iOS build number). "
                  "Older builds see \"Update available\" (can tap Later). 0 = no prompt.",
    )
    min_version_code = models.PositiveIntegerField(
        default=0,
        help_text="Oldest build number still allowed. Older builds get a prompt they can't "
                  "dismiss. 0 = never force. Can't be higher than the latest version.",
    )
    update_url = models.URLField(
        max_length=500, blank=True,
        help_text="Where the Update button goes. Blank on Android = the Play Store page. "
                  "Blank on iOS = no prompt (there's no default App Store link yet).",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Mobile app version"
        verbose_name_plural = "Mobile app versions"
        ordering = ["platform", "environment"]
        constraints = [
            models.UniqueConstraint(fields=["platform", "environment"],
                                    name="uniq_mobile_app_version_platform_env"),
        ]

    def __str__(self):
        return f"{self.get_platform_display()} {self.get_environment_display()}"

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.min_version_code > self.latest_version_code:
            raise ValidationError({"min_version_code": "Can't be higher than the latest version."})

    @property
    def effective_update_url(self):
        return self.update_url.strip() or self.DEFAULT_UPDATE_URLS.get(self.platform, "")
