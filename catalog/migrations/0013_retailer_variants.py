from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("catalog", "0012_retailer_pages")]

    operations = [
        migrations.RenameModel(old_name="SourceVariant", new_name="RetailerVariant"),
    ]
