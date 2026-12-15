import django.core.validators
from django.db import migrations, models

CHOICES = [
    ("default", "Server default"),
    ("10m", "10 minutes"),
    ("30m", "30 minutes"),
    ("1h", "1 hour"),
    ("-1", "Keep loaded"),
    ("0", "Unload immediately"),
]


class Migration(migrations.Migration):
    dependencies = [("assistant", "0005_aimodelservice")]

    operations = [
        migrations.AddField(
            model_name="aimodelservice",
            name="ollama_keep_alive",
            field=models.CharField(choices=CHOICES, default="10m", max_length=10),
        ),
        migrations.AddField(
            model_name="aimodelservice",
            name="ollama_num_ctx",
            field=models.PositiveIntegerField(default=0, validators=[django.core.validators.MaxValueValidator(262144)]),
        ),
        migrations.AddField(
            model_name="assistantmodelprofile",
            name="ollama_keep_alive",
            field=models.CharField(blank=True, choices=CHOICES, default="", max_length=10),
        ),
        migrations.AddField(
            model_name="assistantmodelprofile",
            name="ollama_num_ctx",
            field=models.PositiveIntegerField(
                blank=True, default=None, null=True, validators=[django.core.validators.MaxValueValidator(262144)]
            ),
        ),
    ]
