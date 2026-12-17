from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("analysis", "0011_structuredpoolstatistics")]

    operations = [
        migrations.AddField(
            model_name="analysisrun",
            name="evidence_source_version",
            field=models.CharField(default="content-v1", max_length=30),
        ),
        migrations.AddField(
            model_name="analysisrun",
            name="evidence_source_text",
            field=models.TextField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="structuredmanualdisposition",
            name="evidence_source_text",
            field=models.TextField(blank=True, null=True),
        ),
    ]
