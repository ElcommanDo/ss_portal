from django.db import migrations

# Eng. Abdel Monem Attiah and Eng. Amr El-Mekky must not appear in the task
# assignment pickers or in the team-member task-count lists.
HIDDEN_USERNAMES = ["abd.mon.sh", "afarouk"]


def hide(apps, schema_editor):
    User = apps.get_model("app", "CustomUser")
    User.objects.filter(username__in=HIDDEN_USERNAMES).update(hide_from_tasks=True)


def unhide(apps, schema_editor):
    User = apps.get_model("app", "CustomUser")
    User.objects.filter(username__in=HIDDEN_USERNAMES).update(hide_from_tasks=False)


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0033_tasks_v2"),
    ]

    operations = [
        migrations.RunPython(hide, unhide),
    ]
