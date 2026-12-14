from django.db import migrations

DEFAULT_TYPES = ["Delivery", "Preparation", "Learning", "Analysis", "Execution",
                 "Communication", "Documentation", "Testing", "Other"]


def seed(apps, schema_editor):
    ActivityType = apps.get_model("app", "ActivityType")
    for i, name in enumerate(DEFAULT_TYPES, start=1):
        ActivityType.objects.get_or_create(name=name, defaults={"sort_order": i * 10})


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0038_task_chat_activity_types"),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
