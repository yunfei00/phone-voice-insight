from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("analysis", "0010_analysisrun_pool_profile")]

    operations = [
        migrations.CreateModel(
            name="StructuredPoolStatistics",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("reset_at", models.DateTimeField(blank=True, null=True)),
            ],
        ),
    ]
