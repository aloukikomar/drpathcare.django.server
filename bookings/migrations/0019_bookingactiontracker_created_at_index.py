from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY: no table lock while it builds; can't run in a transaction.
    atomic = False

    dependencies = [
        ("bookings", "0018_alter_booking_created_at_and_more"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="bookingactiontracker",
            index=models.Index(fields=["-created_at"], name="bat_created_at_desc_idx"),
        ),
    ]
