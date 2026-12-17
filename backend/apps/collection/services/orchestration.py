"""SourceTarget-level task admission and source-wide execution leases."""

from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import urlparse
from uuid import UUID

from collectors.honor_club.client import FORUM_PATH_PATTERN
from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from apps.collection.models import (
    CollectionSourceLease,
    CollectionStatus,
    CollectionTargetState,
    CollectionTargetStatus,
    CollectionTask,
    CollectionTaskType,
    CollectionTriggerType,
)
from apps.products.models import Product
from apps.sources.models import DataSource, SourceTarget

ACTIVE_STATUSES = (
    CollectionStatus.PENDING,
    CollectionStatus.RUNNING,
    CollectionStatus.PAUSED,
    CollectionStatus.STOPPING,
)
LEASE_TTL = timedelta(minutes=3)
RECOVERY_GRACE = LEASE_TTL


class CollectionAlreadyActive(RuntimeError):
    def __init__(self, task_id: int) -> None:
        super().__init__(f"采集入口已有执行中的任务 #{task_id}")
        self.task_id = task_id


class CollectionSourceBusy(RuntimeError):
    def __init__(self, task_id: int | None) -> None:
        super().__init__(f"数据来源正在由任务 #{task_id} 采集" if task_id is not None else "数据来源正在历史修复")
        self.task_id = task_id


def source_lease_conflict(lease: CollectionSourceLease, *, task_id: int, now: datetime) -> bool:
    return bool(
        lease.expires_at
        and lease.expires_at > now
        and (
            (lease.owner_task_id is not None and lease.owner_task_id != task_id)
            or (lease.owner_task_id is None and lease.owner_token is not None)
        )
    )


class DuplicateCollectionExecution(RuntimeError):
    """A stale or duplicate broker message tried to execute a task."""


class StaleCollectionExecution(RuntimeError):
    """A superseded worker tried to persist progress for an old execution generation."""


def recover_stale_stopping_tasks(product_id: int | None) -> int:
    """Recover abandoned STOPPING tasks after the source lease and grace period expire.

    Call under the product row lock, before task admission. Never reclaim a live lease.
    """
    now = timezone.now()
    recovered = 0
    stale = CollectionTask.objects.select_for_update().filter(
        status=CollectionStatus.STOPPING,
        updated_at__lt=now - LEASE_TTL,
    )
    if product_id is None:
        stale = stale.filter(source_target__product__isnull=True)
    else:
        stale = stale.filter(source_target__product_id=product_id)
    for task in stale:
        lease = CollectionSourceLease.objects.filter(source_id=task.source_target.source_id).first()
        if lease and lease.owner_task_id == task.id and lease.expires_at and lease.expires_at > now:
            continue
        task.status = CollectionStatus.CANCELLED
        task.finished_at = now
        task.error_message = "WORKER_LOST_DURING_STOP: 停止过程中 Worker 失联。系统自动回收。"
        task.execution_token = None
        task.heartbeat_at = None
        task.dispatch_token = None
        task.dispatched_at = None
        task.save(
            update_fields=(
                "status",
                "finished_at",
                "error_message",
                "execution_token",
                "heartbeat_at",
                "dispatch_token",
                "dispatched_at",
                "updated_at",
            )
        )
        task.runs.filter(status=CollectionStatus.RUNNING).update(
            status=CollectionStatus.CANCELLED,
            finished_at=now,
            error_message=task.error_message,
            checkpoint_json=task.last_checkpoint,
        )
        CollectionSourceLease.objects.filter(owner_task_id=task.id).update(
            owner_task=None, owner_token=None, expires_at=None, updated_at=now
        )
        CollectionTargetState.objects.filter(active_task_id=task.id).update(
            active_task=None,
            status=CollectionTargetStatus.DEGRADED,
            last_error=task.error_message,
            updated_at=now,
        )
        recovered += 1
    return recovered


@transaction.atomic
def create_collection_task(
    *,
    source_target: SourceTarget,
    task_type: str,
    trigger_type: str = CollectionTriggerType.MANUAL,
    requested_limit: int | None = None,
    requested_pages: int | None = None,
) -> CollectionTask:
    # Every admission path locks in the same source -> product -> target order.
    # This serializes competing submissions without deadlocking source dispatch.
    DataSource.objects.select_for_update().get(pk=source_target.source_id)
    if source_target.product_id is not None:
        Product.objects.select_for_update().get(pk=source_target.product_id)
        recover_stale_stopping_tasks(source_target.product_id)
    state, _ = CollectionTargetState.objects.get_or_create(source_target=source_target)
    state = CollectionTargetState.objects.select_for_update().get(pk=state.pk)
    active = _active_scope(source_target).order_by("created_at", "id").first()
    if active is not None:
        raise CollectionAlreadyActive(active.id)
    task = CollectionTask.objects.create(
        source_target=source_target,
        task_type=task_type,
        trigger_type=trigger_type,
        requested_limit=requested_limit,
        requested_pages=requested_pages,
        waiting_reason="等待来源调度",
    )
    state.active_task = task
    state.status = CollectionTargetStatus.WAITING
    state.last_error = ""
    state.save(update_fields=("active_task", "status", "last_error", "updated_at"))
    return task


@transaction.atomic
def claim_existing_task(task: CollectionTask) -> CollectionTargetState:
    DataSource.objects.select_for_update().get(pk=task.source_target.source_id)
    if task.source_target.product_id is not None:
        Product.objects.select_for_update().get(pk=task.source_target.product_id)
    state, _ = CollectionTargetState.objects.get_or_create(source_target=task.source_target)
    state = CollectionTargetState.objects.select_for_update().get(pk=state.pk)
    active = _active_scope(task.source_target).exclude(pk=task.pk).order_by("created_at", "id").first()
    if active is not None:
        raise CollectionAlreadyActive(active.id)
    state.active_task = task
    state.status = CollectionTargetStatus.WAITING
    state.save(update_fields=("active_task", "status", "updated_at"))
    return state


def _active_scope(target: SourceTarget) -> QuerySet[CollectionTask]:
    tasks = CollectionTask.objects.filter(status__in=ACTIVE_STATUSES)
    if target.product_id is None:
        return tasks.filter(source_target_id=target.pk)
    return tasks.filter(source_target__product_id=target.product_id)


def shared_collection_allowed(target: SourceTarget) -> bool:
    if target.source.code == "HONOR_CLUB" and FORUM_PATH_PATTERN.fullmatch(urlparse(target.target_url).path):
        return (
            target.product_id is None
            and settings.HONOR_SHARED_COLLECTION_AUTHORIZED
            and target.is_active
            and target.source.is_active
        )
    return target.product_id is not None or (
        settings.HONOR_SHARED_COLLECTION_AUTHORIZED and target.is_active and target.source.is_active
    )


@transaction.atomic
def acquire_source_lease(task: CollectionTask, execution_token: UUID) -> None:
    lease, _ = CollectionSourceLease.objects.get_or_create(source=task.source_target.source)
    lease = CollectionSourceLease.objects.select_for_update().get(pk=lease.pk)
    now = timezone.now()
    if source_lease_conflict(lease, task_id=task.id, now=now):
        raise CollectionSourceBusy(lease.owner_task_id)
    lease.owner_task = task
    lease.owner_token = execution_token
    lease.expires_at = now + LEASE_TTL
    lease.save(update_fields=("owner_task", "owner_token", "expires_at", "updated_at"))


@transaction.atomic
def acquire_history_repair_lease(source_id: int, token: UUID) -> None:
    DataSource.objects.select_for_update().get(pk=source_id)
    lease, _ = CollectionSourceLease.objects.get_or_create(source_id=source_id)
    lease = CollectionSourceLease.objects.select_for_update().get(pk=lease.pk)
    now = timezone.now()
    if lease.expires_at and lease.expires_at > now and (lease.owner_task_id is not None or lease.owner_token):
        raise CollectionSourceBusy(lease.owner_task_id)
    lease.owner_task = None
    lease.owner_token = token
    lease.expires_at = now + LEASE_TTL
    lease.save(update_fields=("owner_task", "owner_token", "expires_at", "updated_at"))


def renew_history_repair_lease(source_id: int, token: UUID) -> None:
    now = timezone.now()
    renewed = CollectionSourceLease.objects.filter(
        source_id=source_id, owner_task__isnull=True, owner_token=token, expires_at__gt=now
    ).update(expires_at=now + LEASE_TTL, updated_at=now)
    if not renewed:
        raise StaleCollectionExecution("历史修复来源租约已失效")


def release_history_repair_lease(source_id: int, token: UUID) -> None:
    CollectionSourceLease.objects.filter(source_id=source_id, owner_task__isnull=True, owner_token=token).update(
        owner_token=None, expires_at=None, updated_at=timezone.now()
    )


@transaction.atomic
def refresh_source_lease(task_id: int, execution_token: UUID) -> None:
    """Fence stale generations and renew both task heartbeat and source lease."""
    task = CollectionTask.objects.select_for_update().get(pk=task_id)
    now = timezone.now()
    if task.execution_token != execution_token:
        raise StaleCollectionExecution(f"任务 #{task_id} 的执行代次已失效")
    renewed = CollectionSourceLease.objects.filter(
        owner_task_id=task_id, owner_token=execution_token, expires_at__gt=now
    ).update(expires_at=now + LEASE_TTL, updated_at=now)
    if not renewed:
        raise StaleCollectionExecution(f"任务 #{task_id} 的执行租约已失效")
    CollectionTask.objects.filter(pk=task_id, execution_token=execution_token).update(heartbeat_at=now)


def release_source_lease(task_id: int, execution_token: UUID | None = None) -> None:
    queryset = CollectionSourceLease.objects.filter(owner_task_id=task_id)
    if execution_token is not None:
        queryset = queryset.filter(owner_token=execution_token)
    queryset.update(
        owner_task=None,
        owner_token=None,
        expires_at=None,
        updated_at=timezone.now(),
    )


@transaction.atomic
def mark_task_waiting(task_id: int, *, reason: str, dispatch_token: UUID | None = None) -> None:
    task = CollectionTask.objects.select_for_update().get(pk=task_id)
    if task.status != CollectionStatus.PENDING:
        return
    if dispatch_token is not None and task.dispatch_token != dispatch_token:
        return
    task.waiting_reason = reason
    task.dispatch_token = None
    task.dispatched_at = None
    task.save(update_fields=("waiting_reason", "dispatch_token", "dispatched_at", "updated_at"))
    CollectionTargetState.objects.filter(source_target=task.source_target, active_task=task).update(
        status=CollectionTargetStatus.WAITING,
        updated_at=timezone.now(),
    )


@transaction.atomic
def release_target(task: CollectionTask, *, success: bool, verified: bool = False, error: str = "") -> None:
    state = CollectionTargetState.objects.select_for_update().get(source_target=task.source_target)
    if state.active_task_id == task.id:
        state.active_task = None
    now = timezone.now()
    backfill = bool(task.last_checkpoint.get("historical_backfill"))
    if task.task_type == CollectionTaskType.FULL and not backfill:
        state.last_full_task = task
        if verified:
            state.full_verified = True
            state.full_verified_at = now
            state.last_discovered_thread_count = int(task.verification_report.get("discovered_threads", 0))
            state.last_verified_thread_count = int(task.verification_report.get("thread_details_success", 0))
    elif not backfill:
        state.last_incremental_task = task
    if success:
        state.last_success_at = now
        state.status = CollectionTargetStatus.READY if state.full_verified else CollectionTargetStatus.NOT_INITIALIZED
        state.last_error = ""
    else:
        state.last_failure_at = now
        state.status = CollectionTargetStatus.DEGRADED
        state.last_error = error
        if task.task_type == CollectionTaskType.FULL and not backfill:
            state.full_verified = False
            state.full_verified_at = None
    state.save()
