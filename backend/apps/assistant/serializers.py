from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import transaction
from rest_framework import serializers

from apps.accounts.models import AIProviderName
from apps.assistant.models import AIModelService, AssistantConversation, AssistantMessage, AssistantModelProfile
from apps.assistant.security import validate_ai_endpoint
from apps.assistant.service_catalog import automatic_display_name, sync_connection


class AssistantModelProfileSerializer(serializers.ModelSerializer):
    name = serializers.CharField(required=False, allow_blank=True, max_length=80)
    api_key = serializers.CharField(write_only=True, required=False, allow_blank=False, trim_whitespace=True)
    service_id = serializers.IntegerField(read_only=True, allow_null=True)
    service_active = serializers.SerializerMethodField()
    effective_ollama_keep_alive = serializers.CharField(read_only=True)
    effective_ollama_num_ctx = serializers.IntegerField(read_only=True)
    api_key_configured = serializers.SerializerMethodField()
    api_key_masked = serializers.SerializerMethodField()

    class Meta:
        model = AssistantModelProfile
        fields = (
            "id",
            "name",
            "service_id",
            "service_active",
            "automatic_name",
            "supports_vision",
            "ollama_keep_alive",
            "ollama_num_ctx",
            "effective_ollama_keep_alive",
            "effective_ollama_num_ctx",
            "provider",
            "base_url",
            "model",
            "api_key",
            "api_key_configured",
            "api_key_masked",
            "thinking_mode",
            "temperature",
            "timeout_seconds",
            "max_output_tokens",
            "is_active",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")

    def get_service_active(self, obj: AssistantModelProfile) -> bool:
        return obj.service is None or obj.service.is_active

    def get_api_key_configured(self, obj: AssistantModelProfile) -> bool:
        return bool(obj.api_key_ciphertext)

    def get_api_key_masked(self, obj: AssistantModelProfile) -> str:
        return f"••••••••{obj.api_key_last4}" if obj.api_key_last4 else ""

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        instance = self.instance
        provider = attrs.get("provider", getattr(instance, "provider", AIProviderName.OPENAI_COMPATIBLE))
        base_url = str(attrs.get("base_url", getattr(instance, "base_url", "")))
        model = str(attrs.get("model", getattr(instance, "model", ""))).strip()
        has_key = bool(
            attrs.get("api_key") or (instance and instance.api_key_ciphertext) or self.context.get("duplicate_has_key")
        )
        service = instance.service if instance and instance.service_id else None
        if service is not None and instance is not None:
            if (
                provider != service.provider
                or base_url.rstrip("/") != service.base_url.rstrip("/")
                or attrs.get("api_key")
            ):
                raise serializers.ValidationError({"base_url": "共享连接配置请在模型服务中修改。"})
            if service.profiles.exclude(pk=instance.pk).filter(model=model).exists() and model != instance.model:
                raise serializers.ValidationError({"model": "此服务已存在该模型。"})
        elif provider == AIProviderName.FAKE:
            if not settings.DEBUG and not settings.AI_ALLOW_FAKE_PROVIDER:
                raise serializers.ValidationError({"provider": "生产环境不允许使用测试 Provider。"})
        else:
            if not base_url:
                raise serializers.ValidationError({"base_url": "请输入模型服务地址。"})
            attrs["base_url"] = validate_ai_endpoint(base_url, provider=str(provider))
            if provider == AIProviderName.OPENAI_COMPATIBLE and not has_key:
                raise serializers.ValidationError({"api_key": "OpenAI 兼容接口必须配置 API Key。"})
        if not model:
            raise serializers.ValidationError({"model": "请输入实际模型标识。"})
        attrs["model"] = model
        if "name" in attrs:
            attrs["name"] = str(attrs["name"]).strip() or model
        elif instance is None:
            attrs["name"] = model
        if service is not None and instance is not None:
            if attrs.get("automatic_name", instance.automatic_name):
                attrs["name"] = automatic_display_name(service, model, exclude_id=instance.pk)
            elif (
                "name" in attrs
                and AssistantModelProfile.objects.filter(user_id=instance.user_id, name=attrs["name"])
                .exclude(pk=instance.pk)
                .exists()
            ):
                raise serializers.ValidationError({"name": "显示名称已存在。"})
        return attrs

    @transaction.atomic
    def create(self, validated_data: dict[str, Any]) -> AssistantModelProfile:
        api_key = validated_data.pop("api_key", "")
        profile = AssistantModelProfile(user=self.context["request"].user, **validated_data)
        if api_key:
            profile.set_api_key(api_key)
        profile.save()
        return profile

    @transaction.atomic
    def update(self, instance: AssistantModelProfile, validated_data: dict[str, Any]) -> AssistantModelProfile:
        api_key = validated_data.pop("api_key", "")
        if instance.service_id:
            service = AIModelService.objects.select_for_update().get(pk=instance.service_id)
            validated_data.update(sync_connection(service))
        for name, value in validated_data.items():
            setattr(instance, name, value)
        if api_key:
            instance.set_api_key(api_key)
        instance.save()
        return instance


class AssistantMessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = AssistantMessage
        fields = (
            "id",
            "role",
            "content",
            "request_id",
            "status",
            "model_name_snapshot",
            "provider_snapshot",
            "evidence",
            "tool_result",
            "rating",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "latency_ms",
            "error_code",
            "error_message",
            "created_at",
        )


class AssistantConversationSerializer(serializers.ModelSerializer):
    model_profile = serializers.IntegerField(source="model_profile_id", read_only=True, allow_null=True)
    model_display = serializers.SerializerMethodField()
    message_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = AssistantConversation
        fields = (
            "id",
            "title",
            "model_profile",
            "use_default_model",
            "model_display",
            "status",
            "context",
            "last_message_at",
            "message_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "context", "status", "last_message_at", "created_at", "updated_at")

    def get_model_display(self, obj: AssistantConversation) -> str:
        if obj.use_default_model:
            return obj.model_name_snapshot or "个人默认模型"
        if obj.model_profile:
            return obj.model_profile.name
        return obj.model_name_snapshot or "已删除的模型配置"

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs["use_default_model"] = True
        attrs["model_profile"] = None
        return attrs

    def create(self, validated_data: dict[str, Any]) -> AssistantConversation:
        return AssistantConversation.objects.create(user=self.context["request"].user, **validated_data)


class AssistantChatRequestSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    content = serializers.CharField(max_length=4000, trim_whitespace=True)
    product_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    source_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    start_date = serializers.DateField(required=False, allow_null=True)
    end_date = serializers.DateField(required=False, allow_null=True)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        # Legacy assistant clients sent the dashboard's all-time sentinel as a date.
        if isinstance(data, dict):
            data = data.copy()
            if any(str(data.get(key, "")).strip().lower() == "all" for key in ("start_date", "end_date")):
                data.pop("start_date", None)
                data.pop("end_date", None)
            else:
                for key in ("start_date", "end_date"):
                    if data.get(key) == "":
                        data.pop(key, None)
        return super().to_internal_value(data)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("start_date") and attrs.get("end_date") and attrs["start_date"] > attrs["end_date"]:
            raise serializers.ValidationError("开始日期不能晚于结束日期。")
        return attrs
