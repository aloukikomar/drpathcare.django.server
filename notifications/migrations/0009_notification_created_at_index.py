from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY can't run inside a transaction, and doesn't
    # block inserts while it builds (notifications are written constantly).
    atomic = False

    dependencies = [
        ("notifications", "0008_rename_token_pushdevice_expo_push_token_and_more"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="notification",
            index=models.Index(fields=["-created_at"], name="notif_created_at_desc_idx"),
        ),
    ]
