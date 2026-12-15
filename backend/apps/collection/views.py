from collections.abc import Sequence
from typing import Any

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.mixins import CreateModelMixin, ListModelMixin, RetrieveModelMixin
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet, ModelViewSet, ReadOnlyModelViewSet

from apps.accounts.models import UserRole
from apps.accounts.permissions import IsAdministrator, get_user_role
from apps.collection.models import (
    CollectionDiscoveredThread,
    CollectionSchedule,
    CollectionSourceLease,
    CollectionStatus,
    CollectionTargetState,
    CollectionTask,
    CollectionTaskType,
    CollectionTriggerType,
    DiscoveryStatus,
)
from apps.collection.serializers import (
    CollectionScheduleSerializer,
    CollectionTargetStateSerializer,
    CollectionTaskSerializer,
)
from apps.collection.services.orchestration import (
    RECOVERY_GRACE,
    CollectionAlreadyActive,
    claim_existing_task,
    create_collection_task,
    release_source_lease,
    release_target,
    shared_collection_allowed,
)
from apps.collection.services.smart_collection import SmartCollectionRejected, start_smart_collection
from apps.collection.tasks import dispatch_next_source_task, enqueue_collection_task
from apps.reviews.models import ReviewRecord


class BackfillRequestSerializer(serializers.Serializer):
    history_task_id = serializers.IntegerField(min_value=1)
    product_id = serializers.IntegerField(min_value=1, required=False)
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    scope = serializers.ChoiceField(choices=("failed", "discrepancy", "selected"), default="failed")
    thread_ids = serializers.ListField(child=serializers.RegexField(r"^[0-9]{1,20}$"), required=False, max_length=100)
    limit = serializers.IntegerField(min_value=1, max_value=100, default=20)


class CollectionTaskViewSet(CreateModelMixin, ListModelMixin, RetrieveModelMixin, GenericViewSet):
    permission_classes = (IsAdministrator,)
    queryset = CollectionTask.objects.select_related(
        "source_target__source",
        "source_target__product",
    ).prefetch_related("runs")
    serializer_class = CollectionTaskSerializer
    filterset_fields = ("status", "task_type", "source_target", "source_target__source")
    search_fields = ("source_target__name", "source_target__product__name", "error_message")
    ordering_fields = ("created_at", "started_at", "finished_at", "status")

    @action(detail=False, methods=("post",), url_path="historical-backfill")
    def historical_backfill(self, request: Request) -> Response:
        form = BackfillRequestSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        history = self.get_queryset().filter(pk=data["history_task_id"]).first()
        if history is None:
            return Response({"detail": "历史任务不存在"}, status=status.HTTP_404_NOT_FOUND)
        target = history.source_target
        from django.conf import settings
        from django.db.models import F

        if target.source.code != "HONOR_CLUB" or not settings.HONOR_SHARED_COLLECTION_AUTHORIZED:
            return Response({"detail": "荣耀历史补采需要采集授权"}, status=status.HTTP_403_FORBIDDEN)
        rows = history.discovered_threads.order_by("id")
        if data["scope"] == "failed":
            rows = rows.filter(status=DiscoveryStatus.FAILED)
        elif data["scope"] == "discrepancy":
            rows = rows.filter(source_reported_reply_count__gt=F("collected_reply_count"))
        elif not data.get("thread_ids"):
            return Response({"detail": "请选择至少一个帖子 ID"}, status=status.HTTP_400_BAD_REQUEST)
        if ids := data.get("thread_ids"):
            rows = rows.filter(thread_id__in=ids)
        if any(data.get(key) for key in ("product_id", "start_date", "end_date")):
            known = ReviewRecord.objects.filter(source=target.source, record_type="THREAD")
            from django.db.models import Value
            from django.db.models.functions import Concat

            if data.get("product_id"):
                known = known.filter(product_id=data["product_id"])
            for field, lookup in (("start_date", "gte"), ("end_date", "lte")):
                if data.get(field):
                    known = known.filter(**{f"published_at__date__{lookup}": data[field]})
            rows = rows.annotate(thread_external=Concat(Value("thread:"), "thread_id")).filter(
                thread_external__in=known.values("external_id")
            )
        selected = list(rows[: data["limit"]])
        if not selected:
            return Response({"detail": "没有符合条件的已发现帖子"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            with transaction.atomic():
                task = create_collection_task(source_target=target, task_type=CollectionTaskType.FULL)
                task.last_checkpoint = {"phase": "collection", "historical_backfill": True}
                task.save(update_fields=("last_checkpoint", "updated_at"))
                CollectionDiscoveredThread.objects.bulk_create(
                    [
                        CollectionDiscoveredThread(
                            task=task,
                            thread_id=item.thread_id,
                            topic_page=item.topic_page,
                            thread_url=item.thread_url,
                            listing_data=item.listing_data,
                        )
                        for item in selected
                    ]
                )
        except CollectionAlreadyActive:
            return Response({"detail": "已有活动任务"}, status=status.HTTP_409_CONFLICT)
        enqueue_collection_task(task.pk)
        return Response(self.get_serializer(task).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=("post",))
    def pause(self, request: Request, pk: str | None = None) -> Response:
        del request, pk
        with transaction.atomic():
            task = CollectionTask.objects.select_for_update().get(pk=self.get_object().pk)
            if task.status not in {CollectionStatus.PENDING, CollectionStatus.RUNNING} or not (
                task.task_type == CollectionTaskType.FULL or task.source_target.product_id is None
            ):
                return Response({"detail": "当前任务不支持暂停"}, status=status.HTTP_409_CONFLICT)
            task.transition_to(CollectionStatus.PAUSED)
            task.waiting_reason = "等待 Worker 保存进度" if task.execution_token else "用户暂停采集"
            task.dispatch_token = None
            task.dispatched_at = None
            task.save(update_fields=("status", "waiting_reason", "dispatch_token", "dispatched_at", "updated_at"))
            if task.execution_token is None:
                release_source_lease(task.pk)
        return Response({"status": task.status}, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=("post",))
    def resume(self, request: Request, pk: str | None = None) -> Response:
        del request, pk
        with transaction.atomic():
            task = CollectionTask.objects.select_for_update().get(pk=self.get_object().pk)
            if not shared_collection_allowed(task.source_target):
                return Response({"detail": "共享入口尚未取得采集授权"}, status=status.HTTP_403_FORBIDDEN)
            if task.status != CollectionStatus.PAUSED or task.execution_token is not None:
                return Response({"detail": "任务尚未完成暂停"}, status=status.HTTP_409_CONFLICT)
            if task.last_checkpoint.get("historical_backfill"):
                from django.conf import settings

                if not settings.HONOR_SHARED_COLLECTION_AUTHORIZED:
                    return Response({"detail": "荣耀历史补采需要采集授权"}, status=status.HTTP_403_FORBIDDEN)
            task.transition_to(CollectionStatus.PENDING)
            task.waiting_reason = "等待来源调度"
            task.save(update_fields=("status", "waiting_reason", "updated_at"))
        enqueue_collection_task(task.pk, force=True)
        return Response({"status": task.status}, status=status.HTTP_202_ACCEPTED)

    def get_permissions(self) -> Sequence[Any]:
        if self.action == "recover_stale":
            return [IsAdministrator()]
        return super().get_permissions()

    def create(self, request: Request, *args: object, **kwargs: object) -> Response:
        del args, kwargs
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            task = create_collection_task(
                source_target=serializer.validated_data["source_target"],
                task_type=serializer.validated_data.get("task_type", CollectionTaskType.INCREMENTAL),
                trigger_type=CollectionTriggerType.MANUAL,
                requested_limit=serializer.validated_data.get("requested_limit"),
                requested_pages=serializer.validated_data.get("requested_pages"),
            )
        except CollectionAlreadyActive as exc:
            return Response(
                {
                    "code": "COLLECTION_ALREADY_ACTIVE",
                    "detail": str(exc),
                    "active_task_id": exc.task_id,
                },
                status=status.HTTP_409_CONFLICT,
            )
        return Response(self.get_serializer(task).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=("post",))
    def run(self, request: Request, pk: str | None = None) -> Response:
        if pk is None:
            return Response({"detail": "缺少任务 ID"}, status=status.HTTP_404_NOT_FOUND)
        with transaction.atomic():
            task = CollectionTask.objects.select_for_update().get(pk=pk)
            if not shared_collection_allowed(task.source_target):
                return Response({"detail": "共享入口尚未取得采集授权"}, status=status.HTTP_403_FORBIDDEN)
            if (
                task.status in {CollectionStatus.FAILED, CollectionStatus.SUCCESS}
                and get_user_role(request.user) != UserRole.ADMIN
            ):
                return Response({"detail": "仅管理员可重新执行历史任务"}, status=status.HTTP_403_FORBIDDEN)
            if task.status == CollectionStatus.SUCCESS and task.last_checkpoint.get("historical_backfill"):
                return Response({"detail": "请创建新的历史补采任务"}, status=status.HTTP_409_CONFLICT)
            if task.status == CollectionStatus.CANCELLED:
                target = task.source_target
                state = CollectionTargetState.objects.filter(source_target=target).first()
                from apps.sources.services.target_validation import target_url_hash

                if (
                    target.source.code != "HONOR_CLUB"
                    or (task.task_type != CollectionTaskType.FULL and target.product_id is not None)
                    or task.last_checkpoint.get("historical_backfill")
                    or task.last_checkpoint.get("phase") not in {"discovery", "collection", "retry", "verification"}
                    or not task.discovered_threads.exists()
                    or not target.is_active
                    or not target.source.is_active
                    or target.validation_status != "VALID"
                    or target.validated_url_hash != target_url_hash(target.target_url)
                    or (state is not None and state.last_error.startswith("采集入口配置已变更"))
                    or target.collection_tasks.filter(
                        task_type=task.task_type, status=CollectionStatus.SUCCESS, created_at__gt=task.created_at
                    ).exists()
                ):
                    return Response({"detail": "该历史任务不具备安全续采条件"}, status=status.HTTP_409_CONFLICT)
            if task.status in {
                CollectionStatus.RUNNING,
                CollectionStatus.PAUSED,
                CollectionStatus.STOPPING,
            }:
                return Response(
                    {"detail": f"当前状态 {task.status} 不允许执行"},
                    status=status.HTTP_409_CONFLICT,
                )
            try:
                claim_existing_task(task)
            except CollectionAlreadyActive as exc:
                return Response(
                    {
                        "code": "COLLECTION_ALREADY_ACTIVE",
                        "detail": str(exc),
                        "active_task_id": exc.task_id,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            if task.status != CollectionStatus.PENDING:
                previous_status = task.status
                if previous_status == CollectionStatus.CANCELLED:
                    task.status = CollectionStatus.PENDING
                    task.trigger_type = CollectionTriggerType.RECOVERY
                    task.finished_at = None
                    task.execution_token = None
                    task.heartbeat_at = None
                    task.dispatch_token = None
                    task.dispatched_at = None
                    task.waiting_reason = "等待从历史检查点恢复"
                else:
                    task.transition_to(CollectionStatus.PENDING)
                task.error_message = ""
                if previous_status == CollectionStatus.SUCCESS:
                    task.last_checkpoint = {}
                elif task.last_checkpoint.get("phase") == "completed":
                    task.discovered_threads.filter(status=DiscoveryStatus.FAILED).update(
                        status=DiscoveryStatus.PENDING, attempts=0, last_error=""
                    )
                    task.last_checkpoint = {**task.last_checkpoint, "phase": "collection", "completed": False}
                task.save(
                    update_fields=(
                        "status",
                        "error_message",
                        "last_checkpoint",
                        "trigger_type",
                        "finished_at",
                        "execution_token",
                        "heartbeat_at",
                        "dispatch_token",
                        "dispatched_at",
                        "waiting_reason",
                        "updated_at",
                    )
                )

        async_result = enqueue_collection_task(task.id, force=True)
        return Response(
            {
                "task_id": task.id,
                "status": CollectionStatus.PENDING,
                "celery_task_id": str(getattr(async_result, "id", "")),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=("post",), url_path="stop", permission_classes=(IsAdministrator,))
    def stop(self, request: Request, pk: str | None = None) -> Response:
        """Request cooperative cancellation; RUNNING workers acknowledge at a safe boundary."""
        del request, pk
        source_id: int | None = None
        with transaction.atomic():
            task = CollectionTask.objects.select_for_update().get(pk=self.get_object().pk)
            if task.status in (CollectionStatus.CANCELLED, CollectionStatus.STOPPING):
                return Response({"task_id": task.id, "status": task.status})
            if task.status == CollectionStatus.PENDING or (
                task.status == CollectionStatus.PAUSED and task.execution_token is None
            ):
                source_id = task.source_target.source_id
                task.transition_to(CollectionStatus.CANCELLED)
                task.finished_at = timezone.now()
                task.save(update_fields=("status", "finished_at", "updated_at"))
                release_source_lease(task.id)
                release_target(task, success=False, error="用户主动取消待执行任务")
            elif task.status in (CollectionStatus.RUNNING, CollectionStatus.PAUSED):
                task.transition_to(CollectionStatus.STOPPING)
                task.save(update_fields=("status", "updated_at"))
            else:
                return Response({"detail": "任务已结束。无法停止。"}, status=status.HTTP_409_CONFLICT)
        if source_id is not None:
            dispatch_next_source_task(source_id, force=True)
        return Response({"task_id": task.id, "status": task.status}, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=("post",), url_path="recover-stale")
    def recover_stale(self, request: Request, pk: str | None = None) -> Response:
        """Explicit, guarded recovery: never override a live source lease."""
        del request, pk
        with transaction.atomic():
            task = (
                CollectionTask.objects.select_for_update()
                .select_related("source_target__source")
                .get(pk=self.get_object().pk)
            )
            if task.status not in (CollectionStatus.PENDING, CollectionStatus.RUNNING):
                return Response({"detail": "任务不是活动状态"}, status=status.HTTP_409_CONFLICT)
            heartbeat = task.heartbeat_at or task.updated_at
            if heartbeat > timezone.now() - RECOVERY_GRACE:
                return Response({"detail": "任务最近仍有更新 无法恢复"}, status=status.HTTP_409_CONFLICT)
            lease = CollectionSourceLease.objects.select_for_update().filter(source=task.source_target.source).first()
            if lease and lease.owner_task_id == task.id and lease.expires_at and lease.expires_at > timezone.now():
                return Response({"detail": "来源租约仍有效 无法恢复"}, status=status.HTTP_409_CONFLICT)
            old_token = task.execution_token
            task.status = CollectionStatus.PENDING
            task.finished_at = None
            task.execution_token = None
            task.heartbeat_at = None
            task.dispatch_token = None
            task.dispatched_at = None
            task.waiting_reason = "管理员确认失联。等待从检查点恢复"
            task.error_message = "STALE_TASK_RECOVERY: 人工确认超时且无有效来源租约"
            task.save(
                update_fields=(
                    "status",
                    "finished_at",
                    "execution_token",
                    "heartbeat_at",
                    "dispatch_token",
                    "dispatched_at",
                    "waiting_reason",
                    "error_message",
                    "updated_at",
                )
            )
            task.runs.filter(status=CollectionStatus.RUNNING).update(
                status=CollectionStatus.FAILED,
                finished_at=timezone.now(),
                error_message=task.error_message,
                checkpoint_json=task.last_checkpoint,
            )
            release_source_lease(task.id, old_token)
            CollectionTargetState.objects.filter(source_target=task.source_target).update(
                active_task=task,
                status="WAITING",
                last_error=task.error_message,
                updated_at=timezone.now(),
            )
        async_result = enqueue_collection_task(task.id, force=True)
        data = self.get_serializer(task).data
        data["celery_task_id"] = str(getattr(async_result, "id", ""))
        return Response(data, status=status.HTTP_202_ACCEPTED)


class CollectionTargetStateViewSet(ReadOnlyModelViewSet):
    serializer_class = CollectionTargetStateSerializer
    queryset = (
        CollectionTargetState.objects.select_related(
            "source_target__source",
            "source_target__product",
            "source_target__collection_schedule",
            "active_task",
            "last_full_task",
            "last_incremental_task",
        )
        .annotate(
            has_historical_data=Exists(ReviewRecord.objects.filter(source_target_id=OuterRef("source_target_id")))
        )
        .filter(source_target__is_active=True)
    )
    filterset_fields = ("source_target__source", "source_target__product", "status", "full_verified")

    def _start(self, request: Request, task_type: str) -> Response:
        del request
        state = self.get_object()
        if not shared_collection_allowed(state.source_target):
            return Response(
                {"code": "AUTHORIZATION_REQUIRED", "detail": "共享入口尚未取得采集授权或未启用"},
                status=status.HTTP_403_FORBIDDEN,
            )
        if state.source_target.validation_status != "VALID":
            return Response(
                {"code": "TARGET_NOT_VALIDATED", "detail": "请先验证采集入口"},
                status=status.HTTP_409_CONFLICT,
            )
        try:
            task = create_collection_task(
                source_target=state.source_target,
                task_type=task_type,
                trigger_type=CollectionTriggerType.MANUAL,
            )
        except CollectionAlreadyActive as exc:
            return Response(
                {
                    "code": "COLLECTION_ALREADY_ACTIVE",
                    "detail": str(exc),
                    "active_task_id": exc.task_id,
                },
                status=status.HTTP_409_CONFLICT,
            )
        async_result = enqueue_collection_task(task.id)
        return Response(
            {
                "task_id": task.id,
                "status": task.status,
                "celery_task_id": str(getattr(async_result, "id", "")),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=("post",), url_path="start-smart")
    def start_smart(self, request: Request, pk: str | None = None) -> Response:
        del pk
        state = self.get_object()
        accept_task_id = request.data.get("accept_exceptions_task_id")
        if accept_task_id is not None:
            if get_user_role(request.user) != UserRole.ADMIN:
                return Response({"detail": "仅管理员可确认异常结案"}, status=status.HTTP_403_FORBIDDEN)
            if type(accept_task_id) is not int or accept_task_id < 1:
                return Response({"detail": "无效的任务编号"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            result = start_smart_collection(
                state.source_target_id,
                accept_task_id=accept_task_id,
                accepted_by=request.user.pk if accept_task_id is not None else None,
            )
        except SmartCollectionRejected as exc:
            return Response({"code": exc.code, "detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(
            {
                "task_id": result.task.id,
                "task_type": result.task.task_type,
                "status": result.task.status,
                "existing": result.existing,
                "recovered": result.recovered,
                "celery_task_id": result.celery_task_id,
            },
            status=status.HTTP_200_OK if result.existing else status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=("post",), url_path="start-full")
    def start_full(self, request: Request, pk: str | None = None) -> Response:
        del pk
        return self._start(request, CollectionTaskType.FULL)

    @action(detail=True, methods=("post",), url_path="start-incremental")
    def start_incremental(self, request: Request, pk: str | None = None) -> Response:
        del pk
        state = self.get_object()
        if not state.full_verified:
            return Response(
                {"code": "FULL_NOT_VERIFIED", "detail": "请先完成全量完整性校验"},
                status=status.HTTP_409_CONFLICT,
            )
        return self._start(request, CollectionTaskType.INCREMENTAL)


class CollectionScheduleViewSet(ModelViewSet):
    queryset = CollectionSchedule.objects.select_related(
        "source_target__source",
        "source_target__product",
    )
    serializer_class = CollectionScheduleSerializer
    filterset_fields = ("enabled", "source_target", "source_target__source", "source_target__product")

    def perform_destroy(self, instance: CollectionSchedule) -> None:
        from apps.collection.services.schedule_service import delete_collection_schedule

        delete_collection_schedule(instance)
        super().perform_destroy(instance)
