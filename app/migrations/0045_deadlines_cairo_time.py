"""
The site switched from UTC to Cairo time. Deadlines are typed in as a wall-clock
date/time (task form, API, reschedule) and were saved as if that were UTC, so
"2 Mar 23:59" would now show as "3 Mar 01:59". Re-read every stored deadline
as Cairo time so each one still shows exactly what was entered.
Other date/times (created, closed, ...) were real moments in time and stay as they are.
"""
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.db import migrations

CAIRO = ZoneInfo("Africa/Cairo")


def _reread(apps, src, dst):
    Task = apps.get_model("app", "Assignement")
    for t in Task.objects.exclude(deadline=None).only("pk", "deadline"):
        wall = t.deadline.astimezone(src).replace(tzinfo=None)
        Task.objects.filter(pk=t.pk).update(deadline=wall.replace(tzinfo=dst))


def forwards(apps, schema_editor):
    _reread(apps, dt_timezone.utc, CAIRO)


def backwards(apps, schema_editor):
    _reread(apps, CAIRO, dt_timezone.utc)


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0044_task_timing_status_date"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
