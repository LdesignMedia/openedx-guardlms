from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("guardlms_openedx", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="connection",
            name="sdk_next_attempt",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="connection",
            name="sdk_refresh_failed",
            field=models.BooleanField(default=False),
        ),
    ]
