from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("assistant", "0006_ollama_residency")]

    operations = [
        migrations.AddField(
            model_name="assistantmodelprofile", name="supports_vision", field=models.BooleanField(default=False)
        ),
    ]
