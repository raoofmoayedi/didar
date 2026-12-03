from django.db import migrations

MODELS = (
    ("BaseProduct", "CatalogProduct", "base product", "catalog product"),
    ("ProductPage", "RetailerProductPage", "product page", "retailer product page"),
    ("SourceVariant", "RetailerVariant", "source variant", "retailer variant"),
    ("PriceObservation", "PriceRecord", "price observation", "price record"),
)


def sync_permissions(apps, schema_editor, reverse=False):
    Permission = apps.get_model("auth", "Permission")
    permissions = Permission.objects.using(schema_editor.connection.alias)
    for old, new, old_label, new_label in MODELS:
        if reverse:
            old, new, old_label, new_label = new, old, new_label, old_label
        for action in ("add", "change", "delete", "view"):
            permissions.filter(
                content_type__app_label="catalog",
                content_type__model__in=(old.lower(), new.lower()),
                codename=f"{action}_{old.lower()}",
            ).update(codename=f"{action}_{new.lower()}", name=f"Can {action} {new_label}")


def restore_permissions(apps, schema_editor):
    sync_permissions(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [("catalog", "0014_price_records")]

    operations = [
        migrations.RenameIndex(
            model_name="catalogproduct",
            old_name="catalog_bas_categor_9d6982_idx",
            new_name="catalog_cat_categor_a7644a_idx",
        ),
        migrations.RunPython(sync_permissions, restore_permissions),
    ]
