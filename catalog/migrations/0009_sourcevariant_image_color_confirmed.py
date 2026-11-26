from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("catalog", "0008_site_suggestions")]

    operations = [
        migrations.AddField(
            model_name="sourcevariant",
            name="image_color_confirmed",
            field=models.BooleanField(default=False),
        )
    ]
