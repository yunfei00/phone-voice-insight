from datetime import date
from urllib.parse import urlparse

from collectors.honor_club.client import FORUM_PATH_PATTERN, validate_honor_url
from django.conf import settings
from rest_framework import serializers

from apps.collection.models import CollectionStatus, CollectionTargetState, CollectionTargetStatus
from apps.sources.models import FORUM_TARGET_TYPES, DataSource, SourceTarget, TargetType


class SourceTargetSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True, default="自动识别")
    collection_authorized = serializers.SerializerMethodField()

    class Meta:
        model = SourceTarget
        fields = (
            "id",
            "product",
            "source",
            "product_name",
            "name",
            "target_type",
            "target_url",
            "external_id",
            "config_json",
            "is_active",
            "collection_authorized",
            "validation_status",
            "validated_at",
            "validation_error_code",
            "validation_error_message",
            "validation_report",
        )
        read_only_fields = (
            "validation_status",
            "validated_at",
            "validation_error_code",
            "validation_error_message",
            "validation_report",
        )

    def get_collection_authorized(self, instance: SourceTarget) -> bool:
        return instance.target_type not in FORUM_TARGET_TYPES or settings.HONOR_SHARED_COLLECTION_AUTHORIZED

    def validate(self, attrs: dict[str, object]) -> dict[str, object]:
        kind = attrs.get("target_type", getattr(self.instance, "target_type", None))
        product = attrs.get("product", getattr(self.instance, "product", None))
        url = str(attrs.get("target_url", getattr(self.instance, "target_url", "")))
        if kind in FORUM_TARGET_TYPES:
            source = attrs.get("source", getattr(self.instance, "source", None))
            expected = "5268" if kind == TargetType.PRODUCT_FORUM else "4508"
            if product is not None or getattr(source, "code", None) != "HONOR_CLUB":
                raise serializers.ValidationError("共享版块必须属于荣耀俱乐部且不绑定产品")
            if not validate_honor_url(url)[0]:
                raise serializers.ValidationError("共享版块网址不合法")
            match = FORUM_PATH_PATTERN.fullmatch(urlparse(url).path)
            if match is None or match.groups() != (expected, "1"):
                raise serializers.ValidationError("共享版块必须使用与类型匹配的首页")
            config = attrs.get("config_json", getattr(self.instance, "config_json", {}))
            if not isinstance(config, dict):
                raise serializers.ValidationError({"config_json": "入口配置必须是对象"})
            if "request_interval_seconds" in config:
                interval = config["request_interval_seconds"]
                if type(interval) is not int or not 3 <= interval <= 60:
                    raise serializers.ValidationError({"config_json": "采集间隔必须为 3 至 60 秒的整数"})
            dates: dict[str, date] = {}
            for key in ("start_date", "end_date"):
                value = config.get(key)
                if value:
                    try:
                        if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                            raise ValueError
                        dates[key] = date.fromisoformat(value)
                    except ValueError as exc:
                        raise serializers.ValidationError({key: "请选择有效日期"}) from exc
            if dates.get("start_date", date.min) > dates.get("end_date", date.max):
                raise serializers.ValidationError("开始日期不能晚于结束日期")
            if not settings.HONOR_SHARED_COLLECTION_AUTHORIZED:
                if attrs.get("is_active"):
                    raise serializers.ValidationError("共享版块尚未取得自动化采集授权")
                attrs["is_active"] = False
        elif product is None:
            raise serializers.ValidationError("该类型入口必须关联产品")
        elif validate_honor_url(url)[0] and FORUM_PATH_PATTERN.fullmatch(urlparse(url).path):
            raise serializers.ValidationError("版块网址仅能用于不绑定产品的共享入口")
        if (
            self.instance
            and kind != self.instance.target_type
            and (kind in FORUM_TARGET_TYPES or self.instance.target_type in FORUM_TARGET_TYPES)
        ):
            raise serializers.ValidationError("不可将已有入口转换为共享版块或反向转换")
        return attrs

    def update(self, instance: SourceTarget, validated_data: dict[str, object]) -> SourceTarget:
        old_config = instance.config_json
        new_config = validated_data.get("config_json", old_config)
        if not isinstance(new_config, dict):
            raise serializers.ValidationError({"config_json": "配置必须是 JSON 对象"})
        scope_changed = {key: value for key, value in old_config.items() if key != "request_interval_seconds"} != {
            key: value for key, value in new_config.items() if key != "request_interval_seconds"
        }
        if (
            instance.target_type in FORUM_TARGET_TYPES
            and (validated_data.get("is_active") is False or scope_changed)
            and instance.collection_tasks.filter(
                status__in=(
                    CollectionStatus.PENDING,
                    CollectionStatus.RUNNING,
                    CollectionStatus.PAUSED,
                    CollectionStatus.STOPPING,
                )
            ).exists()
        ):
            raise serializers.ValidationError("请先停止采集任务再修改配置或禁用入口")
        old_url = instance.target_url
        new_url = str(validated_data.get("target_url", old_url))
        if (
            new_url != old_url
            and instance.collection_tasks.filter(
                status__in=(CollectionStatus.PENDING, CollectionStatus.RUNNING, CollectionStatus.PAUSED)
            ).exists()
        ):
            raise serializers.ValidationError({"target_url": "采集任务运行中; 不能修改入口网址"})
        target = super().update(instance, validated_data)
        if new_url != old_url:
            target.validation_status = "UNVERIFIED"
            target.validated_at = None
            target.validated_url_hash = ""
            target.validation_error_code = ""
            target.validation_error_message = ""
            target.validation_report = {}
            target.save(
                update_fields=(
                    "validation_status",
                    "validated_at",
                    "validated_url_hash",
                    "validation_error_code",
                    "validation_error_message",
                    "validation_report",
                    "updated_at",
                )
            )
        if new_url != old_url or (target.target_type in FORUM_TARGET_TYPES and scope_changed):
            state, _ = CollectionTargetState.objects.get_or_create(source_target=target)
            state.full_verified = False
            state.full_verified_at = None
            state.status = CollectionTargetStatus.NOT_INITIALIZED
            state.last_error = "采集入口配置已变更; 需要重新建立全量基线"
            state.save(update_fields=("full_verified", "full_verified_at", "status", "last_error", "updated_at"))
        return target


class DataSourceSerializer(serializers.ModelSerializer):
    targets = SourceTargetSerializer(many=True, read_only=True)

    class Meta:
        model = DataSource
        fields = ("id", "code", "name", "source_type", "is_active", "targets")
