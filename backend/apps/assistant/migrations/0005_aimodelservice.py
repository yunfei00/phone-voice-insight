from urllib.parse import urlsplit

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def group_existing_profiles(apps, schema_editor):
    from apps.accounts.crypto import CredentialDecryptionError, decrypt_credential

    Profile = apps.get_model("assistant", "AssistantModelProfile")
    Service = apps.get_model("assistant", "AIModelService")
    alias = schema_editor.connection.alias
    groups = {}
    for profile in Profile.objects.using(alias).order_by("pk").iterator():
        try:
            credential = decrypt_credential(profile.api_key_ciphertext) if profile.api_key_ciphertext else ""
            identity = ("decoded", credential)
        except CredentialDecryptionError:
            # Never guess that unreadable credentials belong to the same account.
            identity = ("unreadable", profile.pk)
        key = (profile.user_id, profile.provider, profile.base_url.rstrip("/"), identity)
        service = groups.get(key)
        if service is None:
            try:
                host = urlsplit(profile.base_url).netloc
            except ValueError:
                host = ""
            service = Service.objects.using(alias).create(
                user_id=profile.user_id,
                name=f"{host or profile.provider} #{profile.pk}"[:80],
                provider=profile.provider,
                base_url=profile.base_url,
                api_key_ciphertext=profile.api_key_ciphertext,
                api_key_last4=profile.api_key_last4,
                thinking_mode=profile.thinking_mode,
                temperature=profile.temperature,
                timeout_seconds=profile.timeout_seconds,
                max_output_tokens=profile.max_output_tokens,
            )
            groups[key] = service
        Profile.objects.using(alias).filter(pk=profile.pk).update(service_id=service.pk, automatic_name=False)


class Migration(migrations.Migration):
    dependencies = [("assistant", "0004_assistantmessage_tool_result"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name="AIModelService",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField("创建时间", auto_now_add=True)),
                ("updated_at", models.DateTimeField("更新时间", auto_now=True)),
                ("name", models.CharField(max_length=80)),
                ("provider", models.CharField(choices=[("openai_compatible", "OpenAI 兼容接口"), ("ollama", "本地 Ollama"), ("fake", "测试 Provider")], max_length=30)),
                ("base_url", models.URLField(blank=True, max_length=500)),
                ("api_key_ciphertext", models.TextField(blank=True)),
                ("api_key_last4", models.CharField(blank=True, max_length=4)),
                ("name_prefix", models.CharField(blank=True, max_length=60)),
                ("is_active", models.BooleanField(default=True)),
                ("thinking_mode", models.CharField(blank=True, choices=[("", "跟随模型默认"), ("enabled", "启用"), ("disabled", "禁用")], max_length=10)),
                ("temperature", models.DecimalField(decimal_places=2, default=0, max_digits=3, validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(2)])),
                ("timeout_seconds", models.PositiveSmallIntegerField(default=60, validators=[django.core.validators.MinValueValidator(10), django.core.validators.MaxValueValidator(300)])),
                ("max_output_tokens", models.PositiveIntegerField(default=1500, validators=[django.core.validators.MinValueValidator(128), django.core.validators.MaxValueValidator(32768)])),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ("name", "id")},
        ),
        migrations.AddField(model_name="assistantmodelprofile", name="automatic_name", field=models.BooleanField(default=False)),
        migrations.AddField(model_name="assistantmodelprofile", name="service", field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="profiles", to="assistant.aimodelservice")),
        migrations.RunPython(group_existing_profiles, migrations.RunPython.noop),
    ]
