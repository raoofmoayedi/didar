from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("catalog", "0003_protect_audit_managers")]

    operations = [
        migrations.AddField(
            model_name="source",
            name="crawl_lease_token",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="source",
            name="crawl_lease_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
