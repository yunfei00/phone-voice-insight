"""Raw-record coverage and durable multi-model admission, independent of keyword governance."""

from __future__ import annotations

import logging
from typing import Any

from django.core.cache import cache
from django.db import transaction
from django.db.models import QuerySet

from apps.analysis.models import (
    AnalysisBatch,
    AnalysisBatchStatus,
    AnalysisRun,
    StructuredPoolItem,
    StructuredPoolMember,
    StructuredRunStatus,
)
from apps.analysis.services.model_pool import RAW_HISTORY_REPAIR_VERSION, pool_configured, prepare_pool_batch
from apps.reviews.models import PendingHonorReview, ReviewRecord, VoiceAutomationSetting

logger = logging.getLogger(__name__)
RAW_VERSION = "raw-analysis-v1"
RAW_AUTO_VERSION = "raw-auto-v1"
ACTIVE = (AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING, AnalysisBatchStatus.PAUSED)
COMPLETE = (StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED)


def raw_records(product_id: int | None = None, brand_id: int | None = None) -> QuerySet[ReviewRecord]:
    records = ReviewRecord.objects.all()
    if product_id is not None:
        records = records.filter(product_id=product_id)
    if brand_id is not None:
        records = records.filter(product__brand_id=brand_id)
    return records


def completed_ids() -> QuerySet:
    return AnalysisRun.objects.filter(is_current=True, status__in=COMPLETE).values("content_id")


def pending_records(product_id: int | None = None, brand_id: int | None = None) -> QuerySet[ReviewRecord]:
    # Previously keyword-excluded and never-governed rows are intentionally included.
    return raw_records(product_id, brand_id).exclude(pk__in=completed_ids())


def automatic_candidates() -> QuerySet[ReviewRecord]:
    exhausted = StructuredPoolItem.objects.filter(
        status="FAILED", batch__corpus_version__in=(RAW_VERSION, RAW_AUTO_VERSION, RAW_HISTORY_REPAIR_VERSION)
    ).values("content_id")
    return pending_records().exclude(pk__in=exhausted)


def active_batches() -> QuerySet[AnalysisBatch]:
    return AnalysisBatch.objects.filter(prompt_version="structured_analysis_v1", dry_run=False, status__in=ACTIVE)


def raw_progress(product_id: int | None, brand_id: int | None) -> dict[str, Any]:
    records = raw_records(product_id, brand_id)
    total = records.count()
    analyzed = records.filter(pk__in=completed_ids()).count()
    pending = records.exclude(pk__in=completed_ids())
    failed = pending.filter(pk__in=AnalysisRun.objects.filter(status=StructuredRunStatus.FAILED).values("content_id"))
    scoped = active_batches()
    if product_id is not None:
        scoped = scoped.filter(product_id=product_id)
    if brand_id is not None:
        scoped = scoped.filter(product__brand_id=brand_id)
    queued = StructuredPoolItem.objects.filter(batch_id__in=scoped.values("pk"))
    return {
        "total": total,
        "ai_completed": analyzed,
        "remaining": total - analyzed,
        "failed_pending": failed.count(),
        "active": active_batches().exists(),
        "active_batch_count": scoped.count(),
        "running": queued.filter(status="RUNNING").count(),
        "queued": queued.filter(status="PENDING").count(),
        "unassigned_count": PendingHonorReview.objects.count() if product_id is None and brand_id is None else 0,
    }


def enqueue_raw_batches(
    user_id: int,
    *,
    product_id: int | None = None,
    brand_id: int | None = None,
    source_id: int | None = None,
    automatic: bool = False,
    token_limit: int | None = None,
) -> dict[str, Any]:
    from apps.analysis.tasks import run_structured_pool_cycle

    if not pool_configured() or not StructuredPoolMember.objects.filter(enabled=True).exists():
        return {"queued": 0, "error_code": "AI_NOT_CONFIGURED"}
    # Serialize manual and automatic admissions. Never queue duplicates for another admin.
    lock_key = "structured-raw-admission"
    if not cache.add(lock_key, "1", timeout=600):
        return {"queued": 0, "error_code": "DISPATCH_BUSY"}
    try:
        with transaction.atomic():
            VoiceAutomationSetting.objects.get_or_create(pk=1)
            VoiceAutomationSetting.objects.select_for_update().get(pk=1)
            if active_batches().exists():
                return {"queued": 0, "error_code": "ANALYSIS_ALREADY_RUNNING"}
            if automatic and not VoiceAutomationSetting.objects.get(pk=1).enabled:
                return {"queued": 0, "error_code": "DISABLED"}
            records = (
                automatic_candidates().filter(pk__in=raw_records(product_id, brand_id).values("pk"))
                if automatic
                else pending_records(product_id, brand_id)
            )
            if source_id is not None:
                records = records.filter(source_id=source_id)
            pairs = records.order_by().values_list("product_id", "source_id").distinct()
            if automatic:
                pairs = pairs.order_by("product_id", "source_id")[:1]
            batch_ids: list[int] = []
            count = 0
            for product, source in list(pairs):
                selection = (
                    records.filter(product_id=product, source_id=source).order_by("pk").values_list("pk", flat=True)
                )
                ids = list(selection[:100] if automatic else selection)
                if not ids:
                    continue
                batch = AnalysisBatch.objects.create(
                    created_by_id=user_id,
                    product_id=product,
                    source_id=source,
                    corpus_version=RAW_AUTO_VERSION if automatic else RAW_VERSION,
                    provider="MODEL_POOL",
                    model_name="多模型调度池",
                    prompt_version="structured_analysis_v1",
                    requested_count=len(ids),
                    dry_run=False,
                    max_concurrency=1,
                    requests_per_minute=10,
                    token_limit=token_limit,
                    status=AnalysisBatchStatus.PENDING,
                )
                if not prepare_pool_batch(batch.pk, ids):
                    raise RuntimeError("Unable to initialize durable model pool")
                batch_ids.append(batch.pk)
                count += len(ids)
        # The database is authoritative. Beat will recover persisted batches if the broker is offline.
        for batch_id in batch_ids:
            try:
                run_structured_pool_cycle.delay(batch_id)
            except Exception:
                logger.exception("raw_analysis_dispatch_failed batch_id=%s", batch_id)
        return {"queued": count, "batch_ids": batch_ids}
    finally:
        cache.delete(lock_key)
