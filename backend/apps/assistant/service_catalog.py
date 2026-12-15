# ruff: noqa: RUF001
from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import transaction
from rest_framework import serializers

from apps.accounts.models import AIProviderName
from apps.assistant.models import AIModelService, AssistantModelProfile
from apps.assistant.security import validate_ai_endpoint
from apps.assistant.service_health import clear_service_cooldown


def automatic_display_name(service: AIModelService, model: str, *, exclude_id: int | None = None) -> str:
    base = f"{service.name_prefix} - {model}" if service.name_prefix else model
    profiles = AssistantModelProfile.objects.filter(user_id=service.user_id)
    if exclude_id is not None:
        profiles = profiles.exclude(pk=exclude_id)
    names = set(profiles.values_list("name", flat=True))
    name = base[:80]
    number = 2
    while name in names:
        suffix = f" ({number})"
        name = base[: 80 - len(suffix)] + suffix
        number += 1
    return name


def sync_connection(service: AIModelService) -> dict[str, Any]:
    # Compatibility snapshots keep existing callers and rollback usable.
    return {
        "provider": service.provider,
        "base_url": service.base_url,
        "api_key_ciphertext": service.api_key_ciphertext,
        "api_key_last4": service.api_key_last4,
    }


class AIModelServiceSerializer(serializers.ModelSerializer):
    api_key = serializers.CharField(write_only=True, required=False, allow_blank=True)
    api_key_masked = serializers.SerializerMethodField()
    model_count = serializers.SerializerMethodField()

    class Meta:
        model = AIModelService
        fields = (
            "id",
            "name",
            "provider",
            "base_url",
            "api_key",
            "api_key_masked",
            "name_prefix",
            "ollama_keep_alive",
            "ollama_num_ctx",
            "is_active",
            "thinking_mode",
            "temperature",
            "timeout_seconds",
            "max_output_tokens",
            "model_count",
        )

    def get_api_key_masked(self, obj: AIModelService) -> str:
        return f"••••••••{obj.api_key_last4}" if obj.api_key_last4 else ""

    def get_model_count(self, obj: AIModelService) -> int:
        return obj.profiles.count()

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        instance = self.instance
        provider = attrs.get("provider", getattr(instance, "provider", ""))
        url = attrs.get("base_url", getattr(instance, "base_url", ""))
        if instance and instance.profiles.exists() and provider != instance.provider:
            raise serializers.ValidationError({"provider": "已有模型的服务不能改变接口类型，请另建服务。"})
        if provider == AIProviderName.FAKE:
            if not settings.DEBUG and not settings.AI_ALLOW_FAKE_PROVIDER:
                raise serializers.ValidationError({"provider": "生产环境不允许使用测试 Provider。"})
        elif instance is None or url != instance.base_url or provider != instance.provider:
            try:
                attrs["base_url"] = validate_ai_endpoint(url, provider=provider)
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({"base_url": exc.detail}) from exc
        if provider == AIProviderName.OPENAI_COMPATIBLE and not (
            attrs.get("api_key") or (instance and instance.api_key_ciphertext)
        ):
            raise serializers.ValidationError({"api_key": "请输入 API Key。"})
        return attrs

    @transaction.atomic
    def create(self, validated_data: dict[str, Any]) -> AIModelService:
        key = validated_data.pop("api_key", "")
        service = AIModelService(user=self.context["request"].user, **validated_data)
        if key:
            service.set_api_key(key)
        service.save()
        return service

    @transaction.atomic
    def update(self, instance: AIModelService, validated_data: dict[str, Any]) -> AIModelService:
        service = AIModelService.objects.select_for_update().get(pk=instance.pk)
        old_prefix = service.name_prefix
        key = validated_data.pop("api_key", "")
        for field, value in validated_data.items():
            setattr(service, field, value)
        if key:
            service.set_api_key(key)
        service.save()
        service.profiles.update(**sync_connection(service))
        transaction.on_commit(lambda: clear_service_cooldown(service.pk))
        if old_prefix != service.name_prefix:
            for profile in service.profiles.filter(automatic_name=True).order_by("pk"):
                profile.name = automatic_display_name(service, profile.model, exclude_id=profile.pk)
                profile.save(update_fields=("name", "updated_at"))
        return service


class BatchImportSerializer(serializers.Serializer):
    models = serializers.ListField(child=serializers.CharField(max_length=150), min_length=1, max_length=200)


@transaction.atomic
def import_models(service_id: int, names: list[str]) -> tuple[list[AssistantModelProfile], list[str]]:
    service = AIModelService.objects.select_for_update().get(pk=service_id)
    existing = set(service.profiles.values_list("model", flat=True))
    created: list[AssistantModelProfile] = []
    skipped: list[str] = []
    for model in dict.fromkeys(name.strip() for name in names if name.strip()):
        if model in existing:
            skipped.append(model)
            continue
        profile = AssistantModelProfile.objects.create(
            user_id=service.user_id,
            service=service,
            automatic_name=True,
            name=automatic_display_name(service, model),
            model=model,
            thinking_mode=service.thinking_mode,
            temperature=service.temperature,
            timeout_seconds=service.timeout_seconds,
            max_output_tokens=service.max_output_tokens,
            **sync_connection(service),
        )
        existing.add(model)
        created.append(profile)
    return created, skipped
