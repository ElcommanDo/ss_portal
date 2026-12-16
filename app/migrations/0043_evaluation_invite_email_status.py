from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0042_evaluation_test_rounds"),
    ]

    operations = [
        # Invites sent before delivery was tracked are marked "unknown".
        migrations.AddField(
            model_name="evaluationinvite",
            name="email_status",
            field=models.CharField(choices=[("pending", "Waiting to send"), ("sent", "Sent"), ("failed", "Failed"),
                                            ("no_email", "No e-mail address"),
                                            ("unknown", "Unknown (sent before tracking)")],
                                   default="unknown", max_length=10),
        ),
        migrations.AlterField(
            model_name="evaluationinvite",
            name="email_status",
            field=models.CharField(choices=[("pending", "Waiting to send"), ("sent", "Sent"), ("failed", "Failed"),
                                            ("no_email", "No e-mail address"),
                                            ("unknown", "Unknown (sent before tracking)")],
                                   default="pending", max_length=10),
        ),
        migrations.AddField(
            model_name="evaluationinvite",
            name="email_kind",
            field=models.CharField(choices=[("invite", "Invitation"), ("reminder", "Reminder")], default="invite",
                                   max_length=10),
        ),
        migrations.AddField(
            model_name="evaluationinvite",
            name="email_error",
            field=models.CharField(blank=True, max_length=300),
        ),
        migrations.AddField(
            model_name="evaluationinvite",
            name="email_sent_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
