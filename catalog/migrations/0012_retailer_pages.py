from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("catalog", "0011_catalog_identity")]

    operations = [
        migrations.RenameModel(old_name="ProductPage", new_name="RetailerProductPage"),
    ]
