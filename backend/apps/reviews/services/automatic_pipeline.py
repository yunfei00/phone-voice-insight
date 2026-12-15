"""Bounded raw feedback -> structured AI pipeline; legacy manual governance is retained."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from django.conf import settings
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.accounts.models import UserAIConfiguration, UserRole
from apps.analysis.models import AnalysisBatch, AnalysisBatchStatus, AnalysisRun
from apps.analysis.services.model_pool import pool_configured, prepare_pool_batch
from apps.analysis.tasks import run_structured_analysis_batch_task
from apps.products.models import Product
from apps.reviews.models import (
    GovernanceAIReview,
    GovernanceTask,
    VoiceAutomationSetting,
)
from apps.reviews.services.governance_selection import governance_selection
from apps.reviews.services.raw_analysis import automatic_raw_candidates
from apps.reviews.tasks import process_governance_batch


@dataclass(frozen=True)
class AutomaticPipelineResult:
    status: str
    product_id: int
    governance_task_id: int | None = None
    governed: int = 0
    ai_batch_id: int | None = None
    ai_items: int = 0
    accepted: int = 0
    rejected: int = 0
    uncertain: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    structured_batch_id: int | None = None

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _automation_configuration() -> UserAIConfiguration | None:
    configurations = (
        UserAIConfiguration.objects.select_related("user", "user__profile")
        .filter(is_active=True, user__is_active=True)
        .filter(Q(user__is_superuser=True) | Q(user__profile__role__in=(UserRole.ADMIN, UserRole.ANALYST)))
    )
    for configuration in configurations.order_by("user__profile__role", "user_id"):
        if configuration.is_configured:
            return configuration
    return None


def _tokens_used_today() -> int:
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    governance = GovernanceAIReview.objects.filter(reviewed_at__gte=start).aggregate(
        prompt=Sum("prompt_tokens"), completion=Sum("completion_tokens")
    )
    structured = AnalysisRun.objects.filter(created_at__gte=start).aggregate(
        prompt=Sum("input_tokens"), completion=Sum("output_tokens")
    )
    return sum(
        int(value or 0)
        for value in (
            governance["prompt"],
            governance["completion"],
            structured["prompt"],
            structured["completion"],
        )
    )


def _govern_new_records(product: Product, source_id: int | None, owner_id: int) -> GovernanceTask | None:
    limit = int(settings.AI_AUTOMATION_BATCH_SIZE) * 10
    with transaction.atomic():
        Product.objects.select_for_update().get(pk=product.pk)
        active = GovernanceTask.objects.filter(
            product=product,
            trigger_type=GovernanceTask.TriggerType.AUTOMATIC,
            status__in=(GovernanceTask.Status.PENDING, GovernanceTask.Status.RUNNING),
        ).first()
        if active is not None:
            return active
        ids = governance_selection(product_id=product.id, source_id=source_id, limit=limit)
        if not ids:
            return None
        task = GovernanceTask.objects.create(
            product=product,
            source_id=source_id,
            requested_by_id=owner_id,
            trigger_type=GovernanceTask.TriggerType.AUTOMATIC,
            review_ids=ids,
            total=len(ids),
        )
    process_governance_batch.apply(args=(task.id,), throw=True)
    task.refresh_from_db()
    return task


def automation_is_enabled() -> bool:
    if not settings.AI_AUTOMATION_ENABLED:
        return False
    return VoiceAutomationSetting.objects.filter(pk=1).values_list("enabled", flat=True).first() is not False


def run_automatic_pipeline(product_id: int, source_id: int | None = None) -> AutomaticPipelineResult:
    if not automation_is_enabled():
        return AutomaticPipelineResult(status="DISABLED", product_id=product_id)

    from django.contrib.auth import get_user_model

    configuration = _automation_configuration()
    use_pool = pool_configured()
    owner_id = configuration.user_id if configuration else None
    if use_pool and owner_id is None:
        owner_id = (
            get_user_model().objects.filter(is_active=True)
            .filter(Q(is_superuser=True) | Q(profile__role=UserRole.ADMIN))
            .order_by("pk").values_list("pk", flat=True).first()
        )
    if owner_id is None:
        return AutomaticPipelineResult(status="AI_NOT_CONFIGURED", product_id=product_id)

    with transaction.atomic():
        # Serialize automatic admission across products and protect the shared daily budget.
        VoiceAutomationSetting.objects.get_or_create(pk=1)
        control = VoiceAutomationSetting.objects.select_for_update().get(pk=1)
        if not control.enabled:
            return AutomaticPipelineResult(status="DISABLED", product_id=product_id)
        if AnalysisBatch.objects.filter(
            prompt_version="structured_analysis_v1",
            status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING, AnalysisBatchStatus.PAUSED),
        ).exists():
            return AutomaticPipelineResult(status="STRUCTURED_ACTIVE", product_id=product_id)
        budget = int(settings.AI_AUTOMATION_DAILY_TOKEN_BUDGET)
        remaining = None
        if settings.AI_AUTOMATION_TOKEN_LIMIT_MODE == "LIMITED":
            remaining = max(budget - _tokens_used_today(), 0)
            if remaining <= 0:
                return AutomaticPipelineResult(status="DAILY_BUDGET_EXCEEDED", product_id=product_id)
        candidates = automatic_raw_candidates().filter(product_id=product_id)
        if source_id is not None:
            candidates = candidates.filter(source_id=source_id)
        first = candidates.order_by("pk").first()
        if first is None:
            return AutomaticPipelineResult(status="NO_AI_CANDIDATES", product_id=product_id)
        ids = list(
            candidates.filter(source_id=first.source_id).order_by("pk").values_list("pk", flat=True)[
                :100
            ]
        )
        batch = AnalysisBatch.objects.create(
            created_by_id=owner_id,
            product_id=product_id,
            source_id=first.source_id,
            corpus_version="raw-auto-v1",
            provider="MODEL_POOL" if use_pool else "USER_CONFIG",
            model_name="多模型调度池" if use_pool else "USER_CONFIG",
            prompt_version="structured_analysis_v1",
            requested_count=len(ids),
            dry_run=False,
            max_concurrency=1,
            requests_per_minute=settings.AI_AUTOMATION_REQUESTS_PER_MINUTE,
            token_limit=remaining,
            status=AnalysisBatchStatus.PENDING,
        )
        prepare_pool_batch(batch.pk, ids)

    try:
        run_structured_analysis_batch_task.delay(batch.pk, ids, max_retries=1)
    except Exception:
        # Pool batches are durable and Beat can dispatch them after broker recovery.
        batch.refresh_from_db()
        if not batch.pool_initialized:
            batch.status = AnalysisBatchStatus.FAILED
            batch.error_message = "TASK_DISPATCH_FAILED"
            batch.finished_at = timezone.now()
            batch.save(update_fields=("status", "error_message", "finished_at", "updated_at"))
        return AutomaticPipelineResult(status="TASK_DISPATCH_FAILED", product_id=product_id)
    return AutomaticPipelineResult(status="STRUCTURED_QUEUED", product_id=product_id, structured_batch_id=batch.pk)
