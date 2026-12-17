"""Durable structured-analysis model pool; Windows-safe I/O concurrency."""

from __future__ import annotations

import logging
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import chain
from typing import Any

from ai.providers import (
    AIConnectivityResponse,
    AIProvider,
    AIProviderError,
    AIProviderResponse,
    AIProviderSettings,
    get_ai_provider,
)
from ai.schemas.review_analysis import ReviewAnalysisInput
from django.db import close_old_connections, connection, transaction
from django.db.models import Avg, Count, OuterRef, Q, Subquery, Sum
from django.utils import timezone

from apps.analysis.models import (
    AnalysisBatch,
    AnalysisBatchStatus,
    AnalysisRun,
    StructuredManualDisposition,
    StructuredPoolItem,
    StructuredPoolMember,
    StructuredPoolStatistics,
    StructuredRunStatus,
)
from apps.analysis.services.structured_engine import analyze_content
from apps.analysis.services.vision_input import attachment_urls
from apps.assistant.models import AIModelService, AssistantModelSelection
from apps.assistant.ollama_status import loaded_statuses
from apps.assistant.service_health import mark_service_failed, service_cooling
from apps.reviews.models import ReviewRecord

logger = logging.getLogger(__name__)
LEASE_SECONDS = 90
MAX_WORKERS = 32
MAX_QUALITY_FAILURES = 4
RAW_HISTORY_REPAIR_VERSION = "raw-history-repair-v1"
ACTIVE = (AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING)
TERMINAL = ("SUCCESS", "FAILED", "SKIPPED")
SUCCESS_RUNS = (StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED)
QUALITY_ERRORS = {"STRUCTURED_VALIDATION_FAILED", "AI_EMPTY_RESPONSE", "POOL_ITEM_ERROR", "AI_VISION_REQUEST_REJECTED"}
SOURCE_ERRORS = ("SOURCE_NO_ANALYZABLE_TEXT", "SOURCE_IMAGE_UNAVAILABLE", "SOURCE_VISION_MODEL_REQUIRED")


def _enabled_members():  # type: ignore[no-untyped-def]
    return StructuredPoolMember.objects.filter(enabled=True, profile__is_active=True).exclude(
        profile__service_id__in=AIModelService.objects.filter(is_active=False).values("pk")
    )


def pool_configured() -> bool:
    return (
        StructuredPoolMember.objects.filter(enabled=True).exists()
        or AssistantModelSelection.objects.filter(slot="structured-pool").exists()
    )


@transaction.atomic
def prepare_pool_batch(batch_id: int, content_ids: list[int], *, force: bool = False, max_retries: int = 1) -> bool:
    """Persist exact IDs before publishing work to Celery. Legacy jobs remain compatible."""
    batch = AnalysisBatch.objects.select_for_update().get(pk=batch_id)
    if batch.pool_initialized:
        return True
    if not pool_configured():
        return False
    if batch.status not in ACTIVE:
        return False
    ids = list(dict.fromkeys(content_ids))
    image_ids: set[int] = set()
    for start in range(0, len(ids), 500):
        for content_id, raw_data in ReviewRecord.objects.filter(pk__in=ids[start : start + 500]).values_list(
            "id", "raw_data"
        ):
            if attachment_urls(raw_data):
                image_ids.add(content_id)
    StructuredPoolItem.objects.bulk_create(
        [
            StructuredPoolItem(
                batch=batch,
                content_id=content_id,
                force_reclassify=force,
                max_retries=max_retries,
                prefer_vision=content_id in image_ids,
            )
            for content_id in ids
        ],
        batch_size=500,
    )
    AnalysisBatch.objects.filter(pk=batch_id).update(
        pool_initialized=True,
        provider="MODEL_POOL",
        model_name="多模型调度池",
        requested_count=len(ids),
        total_tokens=0,
        updated_at=timezone.now(),
    )
    return True


def _lease_until() -> datetime:
    return timezone.now() + timedelta(seconds=LEASE_SECONDS)


@transaction.atomic
def _coordinator_claim(batch_id: int, token: str) -> bool:
    batch = (
        AnalysisBatch.objects.select_for_update().filter(pk=batch_id, pool_initialized=True, status__in=ACTIVE).first()
    )
    if batch is None or (batch.pool_dispatch_until and batch.pool_dispatch_until > timezone.now()):
        return False
    AnalysisBatch.objects.filter(pk=batch_id).update(
        pool_dispatch_token=token,
        pool_dispatch_until=_lease_until(),
        status=AnalysisBatchStatus.RUNNING,
        started_at=batch.started_at or timezone.now(),
        updated_at=timezone.now(),
    )
    return True


@transaction.atomic
def recover_expired_items(batch_id: int | None = None) -> int:
    items = StructuredPoolItem.objects.select_for_update().filter(status="RUNNING", lease_until__lte=timezone.now())
    if batch_id is not None:
        items = items.filter(batch_id=batch_id)
    recovered = 0
    for item in items:
        if item.run_id:
            AnalysisRun.objects.filter(pk=item.run_id, status=StructuredRunStatus.RUNNING).update(
                status=StructuredRunStatus.FAILED,
                is_current=False,
                error_code="POOL_WORKER_INTERRUPTED",
                completed_at=timezone.now(),
            )
        item.status = "PENDING"
        item.lease_token = ""
        item.lease_until = None
        item.run = None
        item.error_code = "POOL_WORKER_INTERRUPTED"
        item.save(update_fields=("status", "lease_token", "lease_until", "run", "error_code"))
        recovered += 1
    return recovered


@transaction.atomic
def claim_item(batch_id: int, coordinator: str, member_id: int) -> tuple[int, str] | None:
    """Lock model capacity and the original review, not just a model-specific hash."""
    now = timezone.now()
    batch = (
        AnalysisBatch.objects.select_for_update()
        .filter(
            pk=batch_id,
            pool_dispatch_token=coordinator,
            pool_dispatch_until__gt=now,
            status=AnalysisBatchStatus.RUNNING,
        )
        .first()
    )
    if batch is None:
        return None
    if (batch.token_limit is not None and (batch.total_tokens or 0) >= batch.token_limit) or (
        batch.cost_budget is not None and batch.actual_cost >= batch.cost_budget
    ):
        AnalysisBatch.objects.filter(pk=batch_id).update(status=AnalysisBatchStatus.BUDGET_EXCEEDED, finished_at=now)
        return None
    member = (
        StructuredPoolMember.objects.select_for_update()
        .filter(pk=member_id, enabled=True, profile__is_active=True)
        .first()
    )
    if (
        member is None
        or not member.profile.available
        or service_cooling(member.profile.service_id)
        or (member.cooldown_until and member.cooldown_until > now)
    ):
        return None
    if member.next_request_at and member.next_request_at > now:
        return None
    active = StructuredPoolItem.objects.filter(member_id=member_id, status="RUNNING", lease_until__gt=now).count()
    if active >= (1 if member.failure_streak else member.concurrency):
        return None
    # Scan only eligible records; other batches holding a live lease do not block the queue.
    leased = StructuredPoolItem.objects.filter(status="RUNNING", lease_until__gt=now).values("content_id")
    candidates = (
        StructuredPoolItem.objects.filter(batch_id=batch_id, status="PENDING")
        .exclude(content_id__in=leased)
        .order_by("quality_failures", "id")
    )
    ready_members = [
        row
        for row in _enabled_members()
        .filter(Q(cooldown_until__isnull=True) | Q(cooldown_until__lte=now))
        .select_related("profile")
        if not service_cooling(row.profile.service_id)
    ]
    ready_ids = {row.pk for row in ready_members}
    ready_vision_ids = {row.pk for row in ready_members if row.profile.supports_vision}
    # Separate queues ensure a large picture backlog cannot hide ordinary text items.
    first = candidates.filter(prefer_vision=member.profile.supports_vision)
    second = candidates.filter(prefer_vision=not member.profile.supports_vision)
    for candidate in chain(first[:100], second[:100]):
        attempted = set(candidate.attempted_members)
        if candidate.prefer_vision:
            untried_vision = ready_vision_ids - attempted
            if untried_vision and member_id not in untried_vision:
                continue
        # Prefer another currently usable model after a format or modality rejection.
        if member_id in attempted and ready_ids - attempted:
            continue
        ReviewRecord.objects.select_for_update().get(pk=candidate.content_id)
        if StructuredPoolItem.objects.filter(
            content_id=candidate.content_id, status="RUNNING", lease_until__gt=now
        ).exists():
            continue
        item = StructuredPoolItem.objects.select_for_update().get(pk=candidate.pk)
        if item.status != "PENDING":
            continue
        manual = StructuredManualDisposition.objects.filter(content_id=item.content_id)
        if (batch.corpus_version == RAW_HISTORY_REPAIR_VERSION and manual.exists()) or (
            not batch.corpus_version.startswith("raw-") and manual.filter(status="EXCLUDED").exists()
        ):
            item.status = "SKIPPED"
            item.error_code = "SKIPPED_MANUAL_EXCLUDED"
            item.run = AnalysisRun.objects.create(
                content_id=item.content_id,
                batch_id=batch_id,
                status=StructuredRunStatus.FAILED,
                provider=member.profile.provider,
                model=member.profile.model,
                input_hash="",
                configuration_hash="",
                is_current=False,
                error_code=item.error_code,
                error_message="人工治理已排除; 未调用模型",
                completed_at=timezone.now(),
            )
            item.save(update_fields=("status", "error_code", "run"))
            continue
        if (
            not item.force_reclassify
            and AnalysisRun.objects.filter(
                content_id=item.content_id, is_current=True, status__in=SUCCESS_RUNS
            ).exists()
        ):
            item.status = "SKIPPED"
            item.error_code = "ALREADY_ANALYZED"
            item.save(update_fields=("status", "error_code"))
            continue
        token = str(uuid.uuid4())
        item.status = "RUNNING"
        item.member = member
        item.lease_token = token
        item.lease_until = _lease_until()
        item.attempts += 1
        item.run = None
        item.save(update_fields=("status", "member", "lease_token", "lease_until", "attempts", "run"))
        return item.pk, token
    return None


class RateLimitedProvider(AIProvider):
    """Reserve request slots in the database, including engine validation retries."""

    def __init__(self, provider: AIProvider, member_id: int, claim: tuple[int, str], rpm: int) -> None:
        self.provider = provider
        self.provider_name = provider.provider_name
        self.model = provider.model
        self.supports_vision = provider.supports_vision
        self.member_id = member_id
        self.claim = claim
        self.rpm = rpm

    def analyze_review(
        self, request: ReviewAnalysisInput, *, prompt: str, validation_feedback: str = ""
    ) -> AIProviderResponse:
        while True:
            with transaction.atomic():
                member = (
                    StructuredPoolMember.objects.select_for_update()
                    .filter(pk=self.member_id, enabled=True, profile__is_active=True)
                    .first()
                )
                now = timezone.now()
                if (
                    member is None
                    or not member.profile.available
                    or service_cooling(member.profile.service_id)
                    or (member.cooldown_until and member.cooldown_until > now)
                ):
                    raise AIProviderError("POOL_MODEL_UNAVAILABLE", "Model unavailable")
                owned = StructuredPoolItem.objects.filter(
                    pk=self.claim[0], status="RUNNING", lease_token=self.claim[1], lease_until__gt=now
                )
                if not owned.exists():
                    raise AIProviderError("POOL_LEASE_LOST", "Work item lease expired")
                if not owned.filter(batch__status=AnalysisBatchStatus.RUNNING).exists():
                    raise AIProviderError("POOL_BATCH_STOPPED", "Batch paused or stopped")
                delay = max(0.0, (member.next_request_at - now).total_seconds()) if member.next_request_at else 0.0
                if delay == 0:
                    member.next_request_at = now + timedelta(seconds=60 / min(self.rpm, member.requests_per_minute))
                    member.save(update_fields=("next_request_at",))
                    break
            time.sleep(min(delay, 2))
        return self.provider.analyze_review(request, prompt=prompt, validation_feedback=validation_feedback)

    def check_connectivity(self) -> AIConnectivityResponse:
        return self.provider.check_connectivity()


def _provider(member: StructuredPoolMember, claim: tuple[int, str], rpm: int) -> AIProvider:
    profile = member.profile
    provider = get_ai_provider(
        AIProviderSettings(
            provider=profile.provider,
            base_url=profile.base_url,
            api_key=profile.get_api_key(),
            model=profile.model,
            thinking_mode=profile.thinking_mode,
            timeout_seconds=profile.timeout_seconds,
            temperature=float(profile.temperature),
            max_output_tokens=profile.max_output_tokens,
            ollama_keep_alive=profile.effective_ollama_keep_alive,
            ollama_num_ctx=profile.effective_ollama_num_ctx,
            supports_vision=profile.supports_vision,
        )
    )
    return RateLimitedProvider(provider, member.pk, claim, rpm)


@transaction.atomic
def finish_item(claim: tuple[int, str], member_id: int, run: AnalysisRun | None, error: str = "") -> None:
    # Member then item lock order matches claims. A stale result may not alter the queue.
    member = StructuredPoolMember.objects.select_for_update().filter(pk=member_id).first()
    item = StructuredPoolItem.objects.select_for_update().filter(pk=claim[0]).first()
    if item is None:
        return
    if item.status == "SUCCESS" and run is not None and item.run_id == run.pk:
        if member:
            member.failure_streak = 0
            member.cooldown_until = None
            member.last_error = ""
            member.last_success_at = timezone.now()
            member.save(update_fields=("failure_streak", "cooldown_until", "last_error", "last_success_at"))
        return
    if (
        item.status != "RUNNING"
        or item.lease_token != claim[1]
        or not item.lease_until
        or item.lease_until <= timezone.now()
    ):
        return
    if run is not None and run.status in SUCCESS_RUNS:
        item.status = "SKIPPED"  # Engine reused a previously committed run.
        item.error_code = "ALREADY_ANALYZED"
    else:
        code = error or (run.error_code if run else "POOL_ITEM_ERROR")
        item.error_code = code
        if member and code not in SOURCE_ERRORS:
            mark_service_failed(member.profile.service_id, code)
        if code in SOURCE_ERRORS:
            item.status = "FAILED"  # No model invocation; do not punish or cycle models.
        elif code in QUALITY_ERRORS:
            item.quality_failures += 1
            if member_id not in item.attempted_members:
                item.attempted_members = [*item.attempted_members, member_id]
            untried = _enabled_members().exclude(pk__in=item.attempted_members).exists()
            exhausted = item.quality_failures >= MAX_QUALITY_FAILURES and (item.prefer_vision or not untried)
            item.status = "FAILED" if exhausted else "PENDING"
        else:
            # Connection, credentials, quota, timeout and configuration failures do not spend the item's quality budget.
            item.status = "PENDING"
            if member and code not in {"POOL_LEASE_LOST", "POOL_MODEL_UNAVAILABLE", "POOL_BATCH_STOPPED"}:
                member.failure_streak = min(member.failure_streak + 1, 10)
                member.cooldown_until = timezone.now() + timedelta(
                    seconds=min(300, 30 * 2 ** (member.failure_streak - 1))
                )
                member.last_error = code
                member.save(update_fields=("failure_streak", "cooldown_until", "last_error"))
        if (
            item.status == "FAILED"
            and run is not None
            and not AnalysisRun.objects.filter(content_id=item.content_id, is_current=True).exists()
        ):
            AnalysisRun.objects.filter(pk=run.pk).update(is_current=True)
    item.lease_token = ""
    item.lease_until = None
    item.save(
        update_fields=(
            "status",
            "error_code",
            "quality_failures",
            "attempted_members",
            "lease_token",
            "lease_until",
        )
    )


def _execute_claim(claim: tuple[int, str], member_id: int, rpm: int, *, threaded: bool = True) -> None:
    if threaded:
        close_old_connections()
    run = None
    error = ""
    try:
        member = StructuredPoolMember.objects.select_related("profile").get(pk=member_id)
        item = StructuredPoolItem.objects.get(pk=claim[0])
        if item.lease_token != claim[1] or item.status != "RUNNING":
            return
        provider = _provider(member, claim, rpm)
        run = analyze_content(
            item.content_id,
            provider,
            force=item.force_reclassify,
            max_retries=item.max_retries,
            batch_id=item.batch_id,
            pool_claim=claim,
            allow_vision=member_id not in item.attempted_members,
        )
    except AIProviderError as exc:
        error = exc.code
    except Exception:
        logger.exception("structured_pool_item_failed item_id=%s", claim[0])
        error = "POOL_MODEL_ERROR" if run is None else "POOL_ITEM_ERROR"
    finally:
        try:
            finish_item(claim, member_id, run, error)
        finally:
            if threaded:
                close_old_connections()


@transaction.atomic
def refresh_batch(batch_id: int, token: str) -> str:
    batch = AnalysisBatch.objects.select_for_update().get(pk=batch_id)
    if batch.pool_dispatch_token != token:
        return batch.status
    counts = {row["status"]: row["count"] for row in batch.pool_items.values("status").annotate(count=Count("id"))}
    usage = AnalysisRun.objects.filter(batch_id=batch_id).aggregate(
        input_total=Sum("input_tokens"), output_total=Sum("output_tokens")
    )
    input_tokens = usage["input_total"] or 0
    output_tokens = usage["output_total"] or 0
    processed = sum(counts.get(state, 0) for state in TERMINAL)
    values: dict[str, Any] = {
        "success_count": counts.get("SUCCESS", 0),
        "failed_count": counts.get("FAILED", 0),
        "skipped_count": counts.get("SKIPPED", 0),
        "review_required_count": batch.pool_items.filter(
            status="SUCCESS", run__status=StructuredRunStatus.REVIEW_REQUIRED
        ).count(),
        "prompt_tokens": input_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "actual_cost": (
            Decimal(input_tokens) * batch.input_cost_per_million
            + Decimal(output_tokens) * batch.output_cost_per_million
        )
        / Decimal(1_000_000),
        "updated_at": timezone.now(),
    }
    if batch.status == AnalysisBatchStatus.RUNNING:
        if processed == batch.requested_count:
            batch.status = AnalysisBatchStatus.PARTIAL if counts.get("FAILED", 0) else AnalysisBatchStatus.SUCCESS
            values.update(status=batch.status, finished_at=timezone.now(), error_message="")
        elif not counts.get("RUNNING", 0):
            available = (
                _enabled_members()
                .filter(Q(cooldown_until__isnull=True) | Q(cooldown_until__lte=timezone.now()))
                .exists()
            )
            values["error_message"] = "" if available else "全部模型暂不可用; 等待自动恢复"
        else:
            values["error_message"] = ""
    AnalysisBatch.objects.filter(pk=batch_id, pool_dispatch_token=token).update(**values)
    return batch.status


def run_pool_batch(batch_id: int, *, slice_seconds: float = 60) -> dict[str, Any]:
    """One bounded coordinator cycle. Celery Beat continues idle or interrupted batches."""
    token = str(uuid.uuid4())
    if not _coordinator_claim(batch_id, token):
        return {"batch_id": batch_id, "locked": True}
    active: dict[Future[None], tuple[int, str]] = {}
    deadline = time.monotonic() + slice_seconds
    try:
        recover_expired_items(batch_id)
        batch = AnalysisBatch.objects.get(pk=batch_id)
        workers = min(
            MAX_WORKERS, sum(StructuredPoolMember.objects.filter(enabled=True).values_list("concurrency", flat=True))
        )
        # SQLite is used by the unit tests; real PostgreSQL workers use independent DB connections.
        threaded = connection.vendor != "sqlite"
        with ThreadPoolExecutor(max_workers=max(workers, 1)) as executor:
            while True:
                status = refresh_batch(batch_id, token)
                now = timezone.now()
                heartbeat = AnalysisBatch.objects.filter(
                    pk=batch_id, pool_dispatch_token=token, pool_dispatch_until__gt=now
                ).update(pool_dispatch_until=_lease_until())
                if not heartbeat:
                    break
                for live_claim in active.values():
                    StructuredPoolItem.objects.filter(
                        pk=live_claim[0], lease_token=live_claim[1], status="RUNNING", lease_until__gt=now
                    ).update(lease_until=_lease_until())
                if status != AnalysisBatchStatus.RUNNING or time.monotonic() >= deadline:
                    if not active:
                        break
                else:
                    member_ids = list(_enabled_members().order_by("priority", "id").values_list("id", flat=True))
                    for member_id in member_ids:
                        while len(active) < workers:
                            claim = claim_item(batch_id, token, member_id)
                            if claim is None:
                                break
                            if threaded:
                                active[executor.submit(_execute_claim, claim, member_id, batch.requests_per_minute)] = (
                                    claim
                                )
                                break
                            _execute_claim(claim, member_id, batch.requests_per_minute, threaded=False)
                            break
                if active:
                    done, _ = wait(active, timeout=5, return_when=FIRST_COMPLETED)
                    for future in done:
                        active.pop(future)
                        try:
                            future.result()
                        except Exception:
                            logger.exception("structured_pool_worker_failed batch_id=%s", batch_id)
                else:
                    status = refresh_batch(batch_id, token)
                    if status != AnalysisBatchStatus.RUNNING or not threaded:
                        break
                    ready = (
                        _enabled_members()
                        .filter(Q(cooldown_until__isnull=True) | Q(cooldown_until__lte=timezone.now()))
                        .values_list("profile__service_id", flat=True)
                    )
                    if not any(not service_cooling(service_id) for service_id in ready) or time.monotonic() >= deadline:
                        break
                    time.sleep(1)
        status = refresh_batch(batch_id, token)
        return {"batch_id": batch_id, "status": status}
    finally:
        AnalysisBatch.objects.filter(pk=batch_id, pool_dispatch_token=token).update(
            pool_dispatch_token="", pool_dispatch_until=None, updated_at=timezone.now()
        )


def statistics_reset_at() -> datetime | None:
    return StructuredPoolStatistics.objects.filter(pk=1).values_list("reset_at", flat=True).first()


@transaction.atomic
def reset_model_statistics() -> datetime:
    window, _ = StructuredPoolStatistics.objects.get_or_create(pk=1)
    window = StructuredPoolStatistics.objects.select_for_update().get(pk=window.pk)
    reset_at = timezone.now()
    window.reset_at = reset_at
    window.save(update_fields=("reset_at",))
    return reset_at


def member_status_rows(*, since: datetime | None = None) -> list[dict[str, Any]]:
    rows = []
    now = timezone.now()
    members = list(
        StructuredPoolMember.objects.select_related("profile", "profile__service")
        .filter(enabled=True)
        .order_by("priority", "id")
    )
    profile_ids = [member.profile_id for member in members]
    loaded = loaded_statuses([member.profile for member in members])
    runs = AnalysisRun.objects.all()
    if since is not None:
        runs = runs.filter(started_at__gte=since)
    latest_failure = (
        runs.filter(pool_profile_id=OuterRef("pool_profile_id"), status=StructuredRunStatus.FAILED)
        .exclude(error_code__startswith="POOL_")
        .exclude(error_code__in=SOURCE_ERRORS)
        .order_by("-pk")
    )
    counts = {
        row["pool_profile_id"]: row
        for row in runs.filter(pool_profile_id__in=profile_ids)
        .order_by()
        .values("pool_profile_id")
        .annotate(
            processed_count=Count("content_id", distinct=True, filter=Q(status__in=SUCCESS_RUNS)),
            successful_attempts=Count("pk", filter=Q(status__in=SUCCESS_RUNS)),
            vision_processed_count=Count(
                "content_id", distinct=True, filter=Q(status__in=SUCCESS_RUNS, analysis_mode="VISION")
            ),
            text_fallback_count=Count(
                "content_id", distinct=True, filter=Q(status__in=SUCCESS_RUNS, analysis_mode="TEXT_FALLBACK")
            ),
            average_latency_ms=Avg("latency_ms", filter=Q(status__in=SUCCESS_RUNS)),
            last_error_detail=Subquery(latest_failure.values("error_message")[:1]),
            failed_attempts=Count(
                "pk",
                filter=Q(status=StructuredRunStatus.FAILED)
                & ~Q(
                    error_code__in=(
                        "POOL_LEASE_LOST",
                        "POOL_WORKER_INTERRUPTED",
                        "POOL_BATCH_STOPPED",
                        "POOL_MODEL_UNAVAILABLE",
                        *SOURCE_ERRORS,
                    )
                )
                & ~Q(error_code__startswith="SKIPPED_"),
            ),
        )
    }
    for member in members:
        stats = counts.get(member.profile_id, {})
        attempts = stats.get("successful_attempts", 0) + stats.get("failed_attempts", 0)
        running = StructuredPoolItem.objects.filter(member=member, status="RUNNING", lease_until__gt=now).count()
        state = (
            "DISABLED"
            if not member.profile.available
            else (
                "COOLDOWN"
                if service_cooling(member.profile.service_id) or (member.cooldown_until and member.cooldown_until > now)
                else "RUNNING"
                if running
                else "AVAILABLE"
                if member.last_success_at and not member.failure_streak
                else "UNKNOWN"
            )
        )
        rows.append(
            {
                "model_id": member.profile_id,
                "name": member.profile.name,
                "model": member.profile.model,
                "supports_vision": member.profile.supports_vision,
                "concurrency": member.concurrency,
                "requests_per_minute": member.requests_per_minute,
                "priority": member.priority,
                "status": state,
                "running": running,
                "processed_count": stats.get("processed_count", 0),
                "vision_processed_count": stats.get("vision_processed_count", 0),
                "text_fallback_count": stats.get("text_fallback_count", 0),
                "successful_attempts": stats.get("successful_attempts", 0),
                "failed_attempts": stats.get("failed_attempts", 0),
                "success_rate": round(100 * stats.get("successful_attempts", 0) / attempts, 1) if attempts else None,
                "average_latency_ms": stats.get("average_latency_ms"),
                "last_error_detail": stats.get("last_error_detail") or "",
                "ollama_keep_alive": member.profile.effective_ollama_keep_alive
                if member.profile.provider == "ollama"
                else None,
                **loaded.get(member.profile_id, {}),
                "last_error": member.last_error,
                "cooldown_until": member.cooldown_until,
                "last_success_at": member.last_success_at,
            }
        )
    return rows
