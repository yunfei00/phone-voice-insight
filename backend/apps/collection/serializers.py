from django.db.models import Count, Q
from rest_framework import serializers

from apps.collection.models import CollectionRun, CollectionSchedule, CollectionTargetState, CollectionTask
from apps.sources.models import SourceTarget


class CollectionRunSerializer(serializers.ModelSerializer):
    class Meta:
        model = CollectionRun
        fields = (
            "id",
            "run_number",
            "status",
            "started_at",
            "finished_at",
            "success_count",
            "skipped_count",
            "failure_count",
            "new_threads",
            "known_threads",
            "new_records",
            "duplicate_records",
            "stopped_at_known_boundary",
            "checkpoint_json",
            "error_message",
            "completion_verified",
            "verification_report",
        )


class CollectionTaskSerializer(serializers.ModelSerializer):
    source_name = serializers.CharField(source="source_target.source.name", read_only=True)
    product_name = serializers.CharField(source="source_target.product.name", read_only=True, default="自动识别")
    target_name = serializers.CharField(source="source_target.name", read_only=True)
    runs = CollectionRunSerializer(many=True, read_only=True)
    progress = serializers.SerializerMethodField()

    class Meta:
        model = CollectionTask
        fields = (
            "id",
            "source_target",
            "source_name",
            "product_name",
            "target_name",
            "task_type",
            "trigger_type",
            "status",
            "requested_limit",
            "requested_pages",
            "waiting_reason",
            "dispatched_at",
            "heartbeat_at",
            "started_at",
            "finished_at",
            "last_checkpoint",
            "progress",
            "success_count",
            "skipped_count",
            "failure_count",
            "new_threads",
            "known_threads",
            "new_records",
            "duplicate_records",
            "stopped_at_known_boundary",
            "error_message",
            "completion_verified",
            "verification_report",
            "runs",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "status",
            "waiting_reason",
            "dispatched_at",
            "heartbeat_at",
            "started_at",
            "finished_at",
            "last_checkpoint",
            "success_count",
            "skipped_count",
            "failure_count",
            "new_threads",
            "known_threads",
            "new_records",
            "duplicate_records",
            "stopped_at_known_boundary",
            "error_message",
            "completion_verified",
            "verification_report",
        )

    def get_progress(self, obj: CollectionTask) -> dict[str, int | str | None]:
        checkpoint = obj.last_checkpoint or {}
        phase = str(checkpoint.get("phase", "pending"))
        scanned = int(checkpoint.get("scanned_topic_pages", 0))
        expected = int(checkpoint.get("expected_topic_pages", 0))
        counts = obj.discovered_threads.aggregate(
            total=Count("id"),
            processed=Count("id", filter=Q(status__in=("SUCCESS", "SKIPPED", "BLOCKED_SKIPPED"))),
            reused=Count("id", filter=Q(listing_data__reused_existing=True)),
            failed=Count("id", filter=Q(status="FAILED")),
            deferred=Count("id", filter=Q(retry_at__isnull=False)),
            blocked=Count("id", filter=Q(status="BLOCKED_SKIPPED")),
        )
        total, processed = counts["total"], counts["processed"]
        percentage = None
        if phase == "discovery" and expected:
            percentage = min(30, round(30 * scanned / expected))
        elif phase in ("collection", "retry", "verification", "completed"):
            percentage = min(99, 30 + round(69 * processed / total)) if total else 30
            if phase == "verification":
                percentage = 99
        elif phase == "incremental":
            expected = int(checkpoint.get("incremental_total_pages", 0))
            scanned = max(0, int(checkpoint.get("topic_page", 1)) - 1)
            page_threads = int(checkpoint.get("incremental_page_threads", 0))
            thread_index = int(checkpoint.get("thread_index", 0))
            processed = int(checkpoint.get("incremental_processed_threads", 0))
            total = int(checkpoint.get("incremental_thread_limit", 0))
            page_fraction = min(1.0, thread_index / page_threads) if page_threads else 0
            page_progress = (scanned + page_fraction) / expected if expected else 0
            thread_progress = processed / total if total else 0
            if obj.status != "SUCCESS" and (expected or total):
                percentage = min(99, round(100 * max(page_progress, thread_progress)))
        elif obj.status == "PENDING" and not checkpoint:
            percentage = 0
        if obj.status == "SUCCESS":
            percentage = 100
        return {
            "phase": phase,
            "percentage": percentage,
            "scanned_pages": scanned,
            "total_pages": expected or None,
            "processed_threads": processed,
            "total_threads": total,
            "reused_threads": max(counts["reused"], int(checkpoint.get("fast_skipped_threads", 0))),
            "failed_threads": counts["failed"],
            "deferred_threads": counts["deferred"],
            "deferred_pages": len(checkpoint.get("deferred_pages", {})),
            "blocked_threads": counts["blocked"],
        }

    def validate_source_target(self, value: SourceTarget) -> SourceTarget:
        if not value.is_active:
            raise serializers.ValidationError("不能为停用的采集入口创建任务")
        return value

    def validate(self, attrs: dict) -> dict:
        pages = attrs.get("requested_pages")
        if pages is not None and not 1 <= pages <= 1000:
            raise serializers.ValidationError({"requested_pages": "采集页数必须在 1 至 1000 之间"})
        if attrs.get("task_type") == "FULL":
            attrs["requested_limit"] = None
        return attrs


class CollectionScheduleSerializer(serializers.ModelSerializer):
    source_target = serializers.PrimaryKeyRelatedField(queryset=SourceTarget.objects.all(), validators=[])
    source_name = serializers.CharField(source="source_target.source.name", read_only=True)
    product_name = serializers.CharField(source="source_target.product.name", read_only=True, default="自动识别")
    target_name = serializers.CharField(source="source_target.name", read_only=True)

    class Meta:
        model = CollectionSchedule
        fields = (
            "id",
            "source_target",
            "source_name",
            "product_name",
            "target_name",
            "enabled",
            "interval_hours",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("created_at", "updated_at")

    def validate_source_target(self, value: SourceTarget) -> SourceTarget:
        if not value.is_active:
            raise serializers.ValidationError("不能为停用的采集入口启用定时采集")
        return value

    def create(self, validated_data: dict) -> CollectionSchedule:
        source_target = validated_data.pop("source_target")
        schedule, _ = CollectionSchedule.objects.update_or_create(
            source_target=source_target,
            defaults=validated_data,
        )
        from apps.collection.services.schedule_service import sync_collection_schedule

        sync_collection_schedule(schedule)
        return schedule

    def update(self, instance: CollectionSchedule, validated_data: dict) -> CollectionSchedule:
        for name, value in validated_data.items():
            setattr(instance, name, value)
        instance.save()
        from apps.collection.services.schedule_service import sync_collection_schedule

        sync_collection_schedule(instance)
        return instance


class CollectionTargetStateSerializer(serializers.ModelSerializer):
    source_target = serializers.IntegerField(source="source_target_id", read_only=True)
    source_id = serializers.IntegerField(source="source_target.source_id", read_only=True)
    source_code = serializers.CharField(source="source_target.source.code", read_only=True)
    source_name = serializers.CharField(source="source_target.source.name", read_only=True)
    product_id = serializers.IntegerField(source="source_target.product_id", read_only=True, allow_null=True)
    product_name = serializers.CharField(source="source_target.product.name", read_only=True, default="自动识别")
    target_name = serializers.CharField(source="source_target.name", read_only=True)
    target_url = serializers.CharField(source="source_target.target_url", read_only=True)
    active_task_status = serializers.CharField(source="active_task.status", read_only=True, allow_null=True)
    schedule_id = serializers.SerializerMethodField()
    schedule_enabled = serializers.SerializerMethodField()
    schedule_interval_hours = serializers.SerializerMethodField()
    has_historical_data = serializers.BooleanField(read_only=True)
    validation_status = serializers.CharField(source="source_target.validation_status", read_only=True)
    validated_at = serializers.DateTimeField(source="source_target.validated_at", read_only=True)
    validation_error_message = serializers.CharField(source="source_target.validation_error_message", read_only=True)
    full_exception_summary = serializers.SerializerMethodField()
    last_task_type = serializers.SerializerMethodField()
    last_task_status = serializers.SerializerMethodField()
    last_new_threads = serializers.SerializerMethodField()
    last_new_replies = serializers.SerializerMethodField()
    last_failure_count = serializers.SerializerMethodField()
    progress_stage = serializers.SerializerMethodField()

    class Meta:
        model = CollectionTargetState
        fields = (
            "id",
            "source_target",
            "source_id",
            "source_code",
            "source_name",
            "product_id",
            "product_name",
            "target_name",
            "target_url",
            "status",
            "full_verified",
            "full_verified_at",
            "active_task",
            "active_task_status",
            "last_full_task",
            "last_incremental_task",
            "last_success_at",
            "last_failure_at",
            "last_discovered_thread_count",
            "last_verified_thread_count",
            "full_exception_summary",
            "last_error",
            "schedule_id",
            "schedule_enabled",
            "schedule_interval_hours",
            "has_historical_data",
            "validation_status",
            "validated_at",
            "validation_error_message",
            "last_task_type",
            "last_task_status",
            "last_new_threads",
            "last_new_replies",
            "last_failure_count",
            "progress_stage",
        )

    def get_full_exception_summary(self, instance: CollectionTargetState) -> dict:
        task = instance.last_full_task
        if not instance.full_verified or not task or task.status != "SUCCESS":
            return {}
        report = task.verification_report or {}
        blocked = int(report.get("access_blocked_skipped_threads", 0))
        unresolved = int(report.get("accepted_unresolved_threads", 0))
        if not blocked and not unresolved:
            return {}
        return {
            "task_id": task.pk,
            "blocked_count": blocked,
            "unresolved_count": unresolved,
            "unresolved_thread_ids": report.get("unresolved_thread_ids", [])[:20],
            "unresolved_thread_details": report.get("unresolved_thread_details", [])[:20],
            "access_blocked_thread_details": report.get("access_blocked_thread_details", [])[:20],
        }

    def _last_task(self, instance: CollectionTargetState) -> CollectionTask | None:
        tasks = [
            task for task in (instance.active_task, instance.last_full_task, instance.last_incremental_task) if task
        ]
        return max(tasks, key=lambda task: task.created_at) if tasks else None

    def get_last_task_type(self, instance: CollectionTargetState) -> str | None:
        task = self._last_task(instance)
        return task.task_type if task else None

    def get_last_task_status(self, instance: CollectionTargetState) -> str | None:
        task = self._last_task(instance)
        return task.status if task else None

    def get_last_new_threads(self, instance: CollectionTargetState) -> int:
        task = self._last_task(instance)
        return task.new_threads if task else 0

    def get_last_new_replies(self, instance: CollectionTargetState) -> int:
        task = self._last_task(instance)
        return max(task.new_records - task.new_threads, 0) if task else 0

    def get_last_failure_count(self, instance: CollectionTargetState) -> int:
        task = self._last_task(instance)
        return task.failure_count if task else 0

    def get_progress_stage(self, instance: CollectionTargetState) -> str:
        if not instance.active_task:
            return ""
        return str(instance.active_task.last_checkpoint.get("phase", "pending"))

    def _schedule(self, instance: CollectionTargetState) -> CollectionSchedule | None:
        try:
            return instance.source_target.collection_schedule
        except CollectionSchedule.DoesNotExist:
            return None

    def get_schedule_id(self, instance: CollectionTargetState) -> int | None:
        schedule = self._schedule(instance)
        return schedule.id if schedule else None

    def get_schedule_enabled(self, instance: CollectionTargetState) -> bool:
        schedule = self._schedule(instance)
        return bool(schedule and schedule.enabled)

    def get_schedule_interval_hours(self, instance: CollectionTargetState) -> int | None:
        schedule = self._schedule(instance)
        return schedule.interval_hours if schedule else None
