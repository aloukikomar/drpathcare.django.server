from django.db import migrations, models


def backfill(apps, schema_editor):
    from bookings.utils.dates import backfill_follow_up_dates

    backfill_follow_up_dates(apps.get_model("bookings", "Booking"))


class Migration(migrations.Migration):

    dependencies = [
        ('bookings', '0020_timeslot'),
    ]

    operations = [
        migrations.AddField(
            model_name='booking',
            name='follow_up_date',
            field=models.DateField(blank=True, db_index=True, null=True),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
