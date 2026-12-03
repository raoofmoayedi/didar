from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("catalog", "0010_product_rating")]

    operations = [
        migrations.RenameModel(old_name="BaseProduct", new_name="CatalogProduct"),
    ]
