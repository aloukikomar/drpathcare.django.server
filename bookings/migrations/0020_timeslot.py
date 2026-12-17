from django.db import migrations, models


def seed_time_slots(apps, schema_editor):
    """Idempotent seed: 30-min set active, 1-hour (legacy) and 15-min sets inactive."""
    from bookings.utils.time_slots import build_seed_slots

    TimeSlot = apps.get_model("bookings", "TimeSlot")
    for row in build_seed_slots():
        TimeSlot.objects.get_or_create(
            label=row["label"],
            defaults={k: v for k, v in row.items() if k != "label"},
        )


class Migration(migrations.Migration):

    dependencies = [
        ('bookings', '0019_bookingactiontracker_created_at_index'),
    ]

    operations = [
        migrations.CreateModel(
            name='TimeSlot',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('label', models.CharField(help_text='Exact text stored on bookings, e.g. "5:00 AM - 5:30 AM".', max_length=50, unique=True)),
                ('start_time', models.TimeField()),
                ('end_time', models.TimeField()),
                ('duration_minutes', models.PositiveSmallIntegerField(default=0, editable=False, help_text='Set automatically from the start/end time.')),
                ('is_active', models.BooleanField(default=True, help_text='Inactive = hidden from dropdowns; old bookings/app builds using it still work')),
                ('sort_order', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'ordering': ['sort_order', 'start_time'],
            },
        ),
        migrations.RunPython(seed_time_slots, migrations.RunPython.noop),
    ]
