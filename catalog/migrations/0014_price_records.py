from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("catalog", "0013_retailer_variants")]

    operations = [
        migrations.RenameModel(old_name="PriceObservation", new_name="PriceRecord"),
    ]
