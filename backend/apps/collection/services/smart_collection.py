"""幂等的智能采集决策和 Celery 提交。"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.collection.models import (
    CollectionStatus,
    CollectionTargetState,
    CollectionTask,
    CollectionTaskType,
    CollectionTriggerType,
    DiscoveryStatus,
)
from apps.collection.services.honor_full import _verification_report
from apps.collection.services.orchestration import (
    ACTIVE_STATUSES,
    CollectionAlreadyActive,
    claim_existing_task,
    create_collection_task,
    release_source_lease,
    release_target,
    shared_collection_allowed,
)
from apps.sources.models import SourceTarget, TargetValidationStatus
from apps.sources.services.target_validation import target_url_hash


class SmartCollectionRejected(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SmartCollectionResult:
    task: CollectionTask
    existing: bool
    recovered: bool
    celery_task_id: str = ""


def _recoverable_task(target: SourceTarget, task_type: str) -> CollectionTask | None:
    # A cancelled/failed empty submission must not hide the last real
    # checkpoint. Stop at any later successful or otherwise meaningful task:
    # never reopen an older completed baseline or a bounded backfill.
    tasks = (
        target.collection_tasks.filter(task_type=task_type)
        .filter(Q(last_checkpoint__historical_backfill__isnull=True) | Q(last_checkpoint__historical_backfill=False))
        .order_by("-created_at", "-id")
    )
    for task in tasks.iterator():
        if task.status not in (CollectionStatus.FAILED, CollectionStatus.CANCELLED):
            return None
        has_discovery = task.discovered_threads.exists()
        if not task.last_checkpoint and not has_discovery:
            continue
        phase = str(task.last_checkpoint.get("phase", ""))
        if not has_discovery or phase not in {"discovery", "collection", "retry", "verification", "completed"}:
            return None
        return task
    return None


def _finalize_completed_full(task: CollectionTask, *, accepted_by: int | None = None) -> bool:
    """Re-evaluate a completed failed full scan without issuing any network request.

    Keep individual FAILED rows and historical execution runs intact for audit and backfill.
    An administrator can explicitly accept a bounded number of otherwise unclassified
    detail failures, but never missing list pages or work that has not been attempted.
    """
    checkpoint = task.last_checkpoint or {}
    if (
        task.source_target.source.code != "HONOR_CLUB"
        or task.task_type != CollectionTaskType.FULL
        or task.status != CollectionStatus.FAILED
        or task.execution_token is not None
        or checkpoint.get("historical_backfill")
        or checkpoint.get("phase") != "completed"
        or checkpoint.get("completed") is not True
        or not task.error_message.startswith("FULL_VERIFICATION_FAILED:")
        or task.runs.filter(status=CollectionStatus.RUNNING).exists()
    ):
        return False

    report = {
        **(task.verification_report or {}),
        **_verification_report(task, checkpoint, int(checkpoint.get("retry_count", 0))),
    }
    if report["pending_thread_count"] or not report["discovered_threads"]:
        return False
    if report["expected_topic_pages"] <= 0 or report["expected_topic_pages"] != report["scanned_topic_pages"]:
        return False
    failures = report["thread_details_failed"]
    if report["discovered_threads"] != (
        report["thread_details_success"]
        + report["product_skipped_threads"]
        + report["access_blocked_skipped_threads"]
        + failures
    ):
        return False
    if not report["thread_details_success"] and not report["product_skipped_threads"]:
        return False

    if not report["completion_verified"]:
        # Explicit administrator acknowledgement is distinct from automatic
        # transport-error tolerance: the failed rows are NOT claimed collected.
        if not 0 < failures <= report["isolated_failure_limit"]:
            return False
        if any(detail["attempts"] < 1 for detail in report["unresolved_thread_details"]):
            return False
        if accepted_by is None:
            raise SmartCollectionRejected(
                "FINALIZE_CONFIRM_REQUIRED",
                "列表已扫描完成; 请点击跳过异常帖子并完成, 无需再次重试。",
            )
        report["completion_verified"] = True
        report["verification_outcome"] = "COMPLETED_WITH_EXCEPTIONS"
        report["accepted_unresolved_threads"] = failures
        report["verification_warnings"].append(
            "Administrator accepted isolated unresolved posts; details remain available for backfill."
        )

    now = timezone.now()
    report["previous_task_error"] = task.error_message
    if task.finished_at is not None:
        report["previous_finished_at"] = task.finished_at.isoformat()
    report["finalized_without_refetch_at"] = now.isoformat()
    if accepted_by is not None:
        report["accepted_by_admin_id"] = accepted_by
    # Claim the same scope as ordinary collection admission before changing the
    # baseline. A competing product task must not be overwritten.
    claim_existing_task(task)
    task.status = CollectionStatus.SUCCESS
    task.completion_verified = True
    task.verification_report = report
    task.finished_at = now
    task.error_message = ""
    task.waiting_reason = ""
    task.dispatch_token = None
    task.dispatched_at = None
    task.heartbeat_at = None
    task.save(
        update_fields=(
            "status",
            "completion_verified",
            "verification_report",
            "finished_at",
            "error_message",
            "waiting_reason",
            "dispatch_token",
            "dispatched_at",
            "heartbeat_at",
            "updated_at",
        )
    )
    release_source_lease(task.pk)
    release_target(task, success=True, verified=True)
    return True


@transaction.atomic
def _admit(
    source_target_id: int, *, accept_task_id: int | None = None, accepted_by: int | None = None
) -> tuple[CollectionTask, bool, bool]:
    target = SourceTarget.objects.select_for_update().select_related("source").get(pk=source_target_id)
    if not shared_collection_allowed(target):
        raise SmartCollectionRejected("AUTHORIZATION_REQUIRED", "共享版块尚未取得自动化采集授权")
    if not target.is_active or not target.source.is_active or not target.target_url:
        raise SmartCollectionRejected("TARGET_NOT_CONFIGURED", "采集入口未配置或未启用")
    if target.validation_status != TargetValidationStatus.VALID or target.validated_url_hash != target_url_hash(
        target.target_url
    ):
        raise SmartCollectionRejected("TARGET_NOT_VALIDATED", "采集入口尚未验证或网址已变更")
    state, _ = CollectionTargetState.objects.get_or_create(source_target=target)
    state = CollectionTargetState.objects.select_for_update().get(pk=state.pk)
    active = target.collection_tasks.filter(status__in=ACTIVE_STATUSES).order_by("created_at", "id").first()
    if active is not None:
        if accept_task_id is not None:
            raise SmartCollectionRejected("COLLECTION_ALREADY_ACTIVE", "请先结束当前采集任务")
        return active, True, False

    task_type = CollectionTaskType.INCREMENTAL if state.full_verified else CollectionTaskType.FULL
    recovery = None
    if not state.last_error.startswith("采集入口配置已变更") and (
        task_type == CollectionTaskType.FULL or target.product_id is None
    ):
        recovery = _recoverable_task(target, task_type)
    if accept_task_id is not None and (recovery is None or recovery.pk != accept_task_id or accepted_by is None):
        raise SmartCollectionRejected("FINALIZE_NOT_ELIGIBLE", "只能结案当前入口最近的完整扫描失败任务")
    if recovery is not None:
        recovery = CollectionTask.objects.select_for_update().get(pk=recovery.pk)
        try:
            if _finalize_completed_full(recovery, accepted_by=accepted_by if accept_task_id is not None else None):
                return recovery, True, False
        except CollectionAlreadyActive as exc:
            raise SmartCollectionRejected("COLLECTION_ALREADY_ACTIVE", str(exc)) from exc
        if accept_task_id is not None:
            raise SmartCollectionRejected(
                "FINALIZE_NOT_ELIGIBLE", "列表未完整扫描、存在未执行帖子或异常数量超过安全范围; 不能直接结案"
            )
        if recovery.last_checkpoint.get("phase") == "completed":
            recovery.discovered_threads.filter(status=DiscoveryStatus.FAILED).update(
                status=DiscoveryStatus.PENDING,
                attempts=0,
                last_error="",
            )
            recovery.last_checkpoint = {**recovery.last_checkpoint, "phase": "collection", "completed": False}
        recovery.trigger_type = CollectionTriggerType.RECOVERY
        recovery.status = CollectionStatus.PENDING
        recovery.finished_at = None
        recovery.error_message = ""
        recovery.dispatch_token = None
        recovery.dispatched_at = None
        recovery.execution_token = None
        recovery.heartbeat_at = None
        recovery.save(
            update_fields=(
                "trigger_type",
                "status",
                "finished_at",
                "error_message",
                "last_checkpoint",
                "dispatch_token",
                "dispatched_at",
                "execution_token",
                "heartbeat_at",
                "updated_at",
            )
        )
        claim_existing_task(recovery)
        return recovery, False, True
    try:
        task = create_collection_task(
            source_target=target,
            task_type=task_type,
            trigger_type=CollectionTriggerType.MANUAL,
        )
    except CollectionAlreadyActive as exc:
        return CollectionTask.objects.get(pk=exc.task_id), True, False
    return task, False, False


def _mark_submission_failed(task: CollectionTask, error: Exception) -> None:
    safe_error = f"CELERY_SUBMISSION_FAILED: {type(error).__name__}"
    with transaction.atomic():
        locked = CollectionTask.objects.select_for_update().select_related("source_target").get(pk=task.pk)
        if locked.status == CollectionStatus.PENDING:
            locked.status = CollectionStatus.FAILED
            locked.finished_at = timezone.now()
            locked.error_message = safe_error
            locked.save(update_fields=("status", "finished_at", "error_message", "updated_at"))
            release_target(locked, success=False, error=safe_error)


def start_smart_collection(
    source_target_id: int, *, accept_task_id: int | None = None, accepted_by: int | None = None
) -> SmartCollectionResult:
    task, existing, recovered = _admit(source_target_id, accept_task_id=accept_task_id, accepted_by=accepted_by)
    if existing:
        return SmartCollectionResult(task=task, existing=True, recovered=False)
    from apps.collection.tasks import enqueue_collection_task

    try:
        async_result = enqueue_collection_task(task.id)
    except Exception as exc:
        _mark_submission_failed(task, exc)
        raise SmartCollectionRejected("CELERY_SUBMISSION_FAILED", "采集任务提交失败; 请检查 Celery 和 Redis") from exc
    return SmartCollectionResult(
        task=task,
        existing=False,
        recovered=recovered,
        celery_task_id=str(getattr(async_result, "id", "")),
    )
