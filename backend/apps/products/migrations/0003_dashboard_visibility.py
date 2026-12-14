import re
import unicodedata

from django.db import migrations, models


def seed_visible_products(apps, schema_editor):
    Product = apps.get_model("products", "Product")
    for product in Product.objects.using(schema_editor.connection.alias).filter(brand__code="HONOR"):
        keys = {
            re.sub(r"[\s_-]+", "", unicodedata.normalize("NFKC", value)).casefold()
            for value in (product.name, product.normalized_name)
        }
        if keys & {"荣耀power", "荣耀power1", "荣耀power2", "honorpower", "honorpower1", "honorpower2", "power", "power1", "power2"}:
            Product.objects.using(schema_editor.connection.alias).filter(pk=product.pk).update(show_in_dashboard=True)


class Migration(migrations.Migration):
    dependencies = [("products", "0002_seed_initial_products")]
    operations = [
        migrations.AddField(
            model_name="product",
            name="show_in_dashboard",
            field=models.BooleanField("驾驶舱显示", default=False, db_index=True),
        ),
        migrations.RunPython(seed_visible_products, migrations.RunPython.noop),
    ]
