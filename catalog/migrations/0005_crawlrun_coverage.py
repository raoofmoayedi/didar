from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("catalog", "0004_crawl_lease")]

    operations = [
        migrations.AddField(
            model_name="crawlrun",
            name="coverage",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
