"""Celery entry points for bounded structured analysis batches."""

from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from apps.accounts.ai_service import get_user_ai_provider
from apps.analysis.models import (
    AnalysisBatch,
    AnalysisBatchStatus,
    AnalysisRun,
    StructuredManualDisposition,
    StructuredRunStatus,
)
from apps.analysis.services.analysis_runner import error_counts, run_analysis_batch
from apps.analysis.services.model_pool import pool_configured, prepare_pool_batch, recover_expired_items, run_pool_batch
from apps.analysis.services.structured_engine import analyze_content
from apps.reviews.models import AnalysisCorpusItem

logger = logging.getLogger(__name__)


@shared_task(name="run_analysis_batch_task", autoretry_for=(), max_retries=0)
def run_analysis_batch_task(
    batch_id: int,
    corpus_item_ids: list[int],
    *,
    force: bool = False,
    retry_failed: bool = False,
) -> dict[str, Any]:
    batch = AnalysisBatch.objects.get(pk=batch_id)
    item_map = {
        item.id: item
        for item in AnalysisCorpusItem.objects.filter(id__in=corpus_item_ids).select_related(
            "review", "quality", "product", "source"
        )
    }
    items = [item_map[item_id] for item_id in corpus_item_ids if item_id in item_map]
    outcomes = run_analysis_batch(batch, corpus_items=items, force=force, retry_failed=retry_failed)
    return {
        "batch_id": batch.id,
        "status": batch.status,
        "success": batch.success_count,
        "failed": batch.failed_count,
        "skipped": batch.skipped_count,
        "errors": error_counts(outcomes),
    }


@shared_task(name="run_structured_analysis_batch_task", autoretry_for=(), max_retries=0)
def run_structured_analysis_batch_task(
    batch_id: int,
    content_ids: list[int],
    *,
    max_retries: int = 1,
    retry_failed: bool = False,
    force_reclassify: bool = False,
) -> dict[str, Any]:
    batch = AnalysisBatch.objects.select_related("created_by").get(pk=batch_id)
    if batch.created_by is None:
        batch.status = AnalysisBatchStatus.FAILED
        batch.error_message = "BATCH_OWNER_MISSING"
        batch.save()
        return {"batch_id": batch_id, "status": batch.status}
    if batch.pool_initialized or prepare_pool_batch(
        batch_id, content_ids, force=force_reclassify, max_retries=max_retries
    ):
        return _run_pool_cycle(batch_id)
    if retry_failed:
        previous = (
            AnalysisRun.objects.filter(
                batch_id=batch_id,
                content_id__in=content_ids,
                is_current=True,
                status=StructuredRunStatus.FAILED,
            )
            .values("content_id")
            .distinct()
            .count()
        )
        batch.failed_count = max(0, batch.failed_count - previous)
    # A queued task may be cancelled before the worker starts; never revive it.
    started = AnalysisBatch.objects.filter(pk=batch_id, status=AnalysisBatchStatus.PENDING).update(
        status=AnalysisBatchStatus.RUNNING, started_at=timezone.now()
    )
    if not started:
        batch.refresh_from_db()
        return {"batch_id": batch_id, "status": batch.status, "cancelled_or_already_started": True}
    batch.refresh_from_db()
    try:
        from apps.accounts.ai_service import get_structured_ai_provider

        provider = get_structured_ai_provider(batch.created_by)
    except Exception as exc:
        batch.status = AnalysisBatchStatus.FAILED
        batch.error_message = f"{type(exc).__name__}: {exc}"[:1000]
        batch.finished_at = timezone.now()
        batch.save(update_fields=("status", "error_message", "finished_at", "updated_at"))
        return {"batch_id": batch.id, "status": batch.status, "success": 0, "failed": len(content_ids)}
    next_allowed = time.monotonic()
    for content_id in content_ids:
        batch.refresh_from_db(fields=("status", "actual_cost", "total_tokens"))
        if batch.status in (AnalysisBatchStatus.CANCELLED, AnalysisBatchStatus.PAUSED):
            break
        if batch.token_limit and (batch.total_tokens or 0) >= batch.token_limit:
            batch.status = AnalysisBatchStatus.BUDGET_EXCEEDED
            break
        if batch.cost_budget is not None and batch.actual_cost >= batch.cost_budget:
            batch.status = AnalysisBatchStatus.BUDGET_EXCEEDED
            break
        if StructuredManualDisposition.objects.filter(content_id=content_id, status="EXCLUDED").exists():
            # Record the skipped content in the batch failure-details view without
            # changing any previous successful/current analysis for this content.
            AnalysisRun.objects.create(
                content_id=content_id,
                batch=batch,
                status=StructuredRunStatus.FAILED,
                provider=batch.provider,
                model=batch.model_name,
                input_hash="",
                configuration_hash="",
                is_current=False,
                error_code="SKIPPED_MANUAL_EXCLUDED",
                error_message=("人工治理已排除: 本次未调用模型, 请先解除排除再重试。"),
                completed_at=timezone.now(),
            )
            batch.skipped_count += 1
            batch.save(update_fields=("skipped_count", "updated_at"))
            continue
        wait_seconds = next_allowed - time.monotonic()
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        try:
            run = analyze_content(
                content_id, provider, force=force_reclassify, max_retries=max_retries, batch_id=batch.id
            )
        except Exception as exc:
            logger.exception("structured_analysis_item_failed batch_id=%s content_id=%s", batch.id, content_id)
            batch.failed_count += 1
            batch.error_message = f"{type(exc).__name__}: {exc}"[:1000]
            batch.save(update_fields=("failed_count", "error_message", "updated_at"))
            continue
        next_allowed = time.monotonic() + 60 / batch.requests_per_minute
        if run.status in (StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED):
            batch.success_count += 1
            batch.review_required_count += int(run.status == StructuredRunStatus.REVIEW_REQUIRED)
        elif run.status == StructuredRunStatus.FAILED:
            batch.failed_count += 1
        else:
            batch.skipped_count += 1
        batch.prompt_tokens = (batch.prompt_tokens or 0) + (run.input_tokens or 0)
        batch.completion_tokens = (batch.completion_tokens or 0) + (run.output_tokens or 0)
        batch.total_tokens = (batch.prompt_tokens or 0) + (batch.completion_tokens or 0)
        batch.actual_cost += (
            Decimal(run.input_tokens or 0) * batch.input_cost_per_million
            + Decimal(run.output_tokens or 0) * batch.output_cost_per_million
        ) / Decimal(1_000_000)
        batch.save()
    if batch.status == AnalysisBatchStatus.RUNNING:
        processed_count = batch.success_count + batch.failed_count + batch.skipped_count
        batch.status = (
            AnalysisBatchStatus.SUCCESS
            if batch.failed_count == 0 and batch.skipped_count == 0 and processed_count == batch.requested_count
            else AnalysisBatchStatus.PARTIAL
        )
        if processed_count != batch.requested_count:
            batch.error_message = (
                f"BATCH_COUNT_MISMATCH: processed={processed_count}, "
                f"requested={batch.requested_count}, success={batch.success_count}, "
                f"failed={batch.failed_count}, skipped={batch.skipped_count}"
            )
    batch.finished_at = timezone.now()
    batch.save()
    if (
        batch.corpus_version == "structured-reclass-v2"
        and batch.status in (AnalysisBatchStatus.SUCCESS, AnalysisBatchStatus.PARTIAL)
        and content_ids
    ):
        # Historical reclassification is continuous, unlike a manual batch.
        # Cursor advances even when an item fails or is skipped: no repeat storm.
        continue_historical_reclassification.delay(
            batch.created_by_id, batch.requested_count, after_id=max(content_ids)
        )
    return {"batch_id": batch.id, "status": batch.status, "success": batch.success_count, "failed": batch.failed_count}


def _run_pool_cycle(batch_id: int) -> dict[str, Any]:
    cache.delete(f"structured-pool-dispatch:{batch_id}")
    result = run_pool_batch(batch_id)
    if result.get("status") in (AnalysisBatchStatus.SUCCESS, AnalysisBatchStatus.PARTIAL):
        batch = AnalysisBatch.objects.get(pk=batch_id)
        if batch.corpus_version == "structured-reclass-v2":
            last_id = batch.pool_items.order_by("-content_id").values_list("content_id", flat=True).first()
            if last_id is not None:
                continue_historical_reclassification.delay(batch.created_by_id, batch.requested_count, after_id=last_id)
    return result


@shared_task(name="run_structured_pool_cycle")
def run_structured_pool_cycle(batch_id: int) -> dict[str, Any]:
    return _run_pool_cycle(batch_id)


@shared_task(name="dispatch_structured_pool")
def dispatch_structured_pool() -> dict[str, int]:
    from django.db.models import Q

    recovered = recover_expired_items()
    batch_ids = list(
        AnalysisBatch.objects.filter(
            pool_initialized=True, status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING)
        )
        .filter(Q(pool_dispatch_until__isnull=True) | Q(pool_dispatch_until__lte=timezone.now()))
        .order_by("updated_at")
        .values_list("id", flat=True)[:20]
    )
    queued = 0
    for batch_id in batch_ids:
        key = f"structured-pool-dispatch:{batch_id}"
        if not cache.add(key, "1", timeout=120):
            continue
        try:
            run_structured_pool_cycle.delay(batch_id)
        except Exception:
            cache.delete(key)
            logger.exception("structured_pool_dispatch_failed batch_id=%s", batch_id)
        else:
            queued += 1
    return {"queued": queued, "recovered": recovered}


@shared_task(name="dispatch_pending_structured_reviews")
def dispatch_pending_structured_reviews(user_id: int | None = None, product_id: int | None = None) -> dict[str, Any]:
    """Queue one bounded chunk per invocation; Celery Beat can call this periodically.

    Successful and failed current runs are excluded from automatic dispatch. Failures
    require an explicit retry after configuration or model issues are resolved.
    """
    from django.contrib.auth.models import User
    from django.core.cache import cache

    from apps.analysis.models import AnalysisRun
    from apps.reviews.services.raw_analysis import raw_analysis_reviews

    # Disabled by default: legacy periodic dispatch can create unlimited empty batches.
    # Explicit user actions must opt in to this scheduler.
    if user_id is None and not getattr(settings, "STRUCTURED_AUTO_DISPATCH_ENABLED", False):
        return {"queued": 0, "disabled": True}
    lock_key = f"structured-dispatch:{user_id or 'auto'}:{product_id or 'all'}"
    if not cache.add(lock_key, "1", timeout=240):
        return {"queued": 0, "locked": 1}
    try:
        users = (
            User.objects.filter(pk=user_id)
            if user_id
            else User.objects.filter(ai_configuration__is_active=True).order_by("pk")
        )
        for user in users:
            try:
                provider = None if pool_configured() else get_user_ai_provider(user)
            except Exception as exc:
                if user_id:
                    return {"queued": 0, "error_code": "AI_NOT_CONFIGURED", "detail": str(exc)[:200]}
                continue
            active = AnalysisBatch.objects.filter(
                created_by=user,
                prompt_version="structured_analysis_v1",
                status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING),
            )
            if active.exists():
                if user_id:
                    return {"queued": 0, "active_batch_id": active.values_list("id", flat=True).first()}
                continue
            completed = AnalysisRun.objects.filter(
                is_current=True,
                status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED),
            ).values("content_id")
            # Retry model failures on later dispatch cycles, but never loop forever.
            # Count historical runs because each retry replaces the current run.
            from django.db.models import Count, F

            failed_runs = AnalysisRun.objects.filter(status=StructuredRunStatus.FAILED)
            if provider:
                failed_runs = failed_runs.filter(provider=provider.provider_name, model=provider.model)
            else:
                failed_runs = failed_runs.filter(
                    batch__pool_items__status="FAILED", batch__pool_items__content_id=F("content_id")
                )
            failed = (
                failed_runs.values("content_id")
                .annotate(failures=Count("id"))
                .filter(failures__gte=3)
                .values("content_id")
            )
            from apps.analysis.models import StructuredManualDisposition

            corpus = (
                raw_analysis_reviews()
                .exclude(pk__in=completed)
                .exclude(pk__in=failed)
                .exclude(pk__in=StructuredManualDisposition.objects.filter(status="EXCLUDED").values("content_id"))
            )
            if product_id is not None:
                corpus = corpus.filter(product_id=product_id)
            first = corpus.order_by("id").first()
            if first is None:
                continue
            ids = list(
                corpus.filter(product_id=first.product_id, source_id=first.source_id)
                .order_by("id")
                .values_list("id", flat=True)[:100]
            )
            batch = AnalysisBatch.objects.create(
                created_by=user,
                product_id=first.product_id,
                source_id=first.source_id,
                corpus_version="structured-v1",
                provider=provider.provider_name if provider else "MODEL_POOL",
                model_name=provider.model if provider else "多模型调度池",
                prompt_version="structured_analysis_v1",
                requested_count=len(ids),
                dry_run=False,
                max_concurrency=1,
                requests_per_minute=10,
                status=AnalysisBatchStatus.PENDING,
                total_tokens=0,
            )
            try:
                prepare_pool_batch(batch.id, ids)
                task = run_structured_analysis_batch_task.delay(batch.id, ids)
            except Exception as exc:
                batch.status = AnalysisBatchStatus.FAILED
                batch.error_message = f"TASK_DISPATCH_FAILED: {type(exc).__name__}: {exc}"[:1000]
                batch.finished_at = timezone.now()
                batch.save(update_fields=("status", "error_message", "finished_at", "updated_at"))
                logger.exception("structured_dispatch_failed batch_id=%s", batch.id)
                return {"queued": 0, "batch_id": batch.id, "error_code": "TASK_DISPATCH_FAILED"}
            return {"queued": len(ids), "batch_id": batch.id, "celery_task_id": task.id}
        return {"queued": 0}
    finally:
        cache.delete(lock_key)


@shared_task(name="recover_stale_structured_batches")
def recover_stale_structured_batches() -> int:
    """Mark orphaned batches interrupted; the next dispatch resumes pending corpus."""
    from datetime import timedelta

    cutoff = timezone.now() - timedelta(seconds=60 * 60 + int(getattr(settings, "CELERY_TASK_TIME_LIMIT", 7200)))
    stale = AnalysisBatch.objects.filter(
        prompt_version="structured_analysis_v1",
        status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING),
        updated_at__lt=cutoff,
        pool_initialized=False,
    )
    return stale.update(
        status=AnalysisBatchStatus.FAILED,
        error_message="WORKER_INTERRUPTED: batch did not report progress for two hours",
        finished_at=timezone.now(),
    )


@shared_task(name="continue_historical_reclassification", max_retries=0)
def continue_historical_reclassification(user_id: int, chunk_size: int = 100, after_id: int = 0) -> dict[str, Any]:
    """Schedule the next bounded chunk, excluding every record already attempted in this campaign.

    Per-item failures are recorded and excluded from this pass; later chunks continue.\n
    Operators can explicitly retry failed items after the pass completes.
    """
    from django.db import transaction

    from apps.reviews.services.raw_analysis import raw_analysis_reviews

    if not 1 <= chunk_size <= 500:
        return {"queued": 0, "error_code": "INVALID_CHUNK_SIZE"}
    with transaction.atomic():
        from django.contrib.auth import get_user_model

        owner = get_user_model().objects.select_for_update().filter(pk=user_id, is_active=True).first()
        if owner is None:
            return {"queued": 0, "error_code": "OWNER_MISSING"}
        active = AnalysisBatch.objects.filter(
            prompt_version="structured_analysis_v1",
            status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING),
        )
        if active.exists():
            return {"queued": 0, "active_batch": active.values_list("id", flat=True).first()}
        attempted = AnalysisRun.objects.filter(batch__corpus_version="structured-reclass-v2").values("content_id")
        corpus = raw_analysis_reviews().filter(pk__gt=after_id).exclude(pk__in=attempted).order_by("id")
        first = corpus.first()
        if first is None:
            return {"queued": 0, "complete": True}
        # Continue historical reclassification only; ordinary manual batches remain one-shot.
        ids = list(corpus.values_list("id", flat=True)[:chunk_size])
        batch = AnalysisBatch.objects.create(
            created_by=owner,
            product_id=first.product_id,
            source_id=first.source_id,
            corpus_version="structured-reclass-v2",
            provider="USER_CONFIG",
            model_name="USER_CONFIG",
            prompt_version="structured_analysis_v1",
            requested_count=len(ids),
            dry_run=False,
            max_concurrency=1,
            requests_per_minute=10,
            status=AnalysisBatchStatus.PENDING,
            total_tokens=0,
        )
        prepare_pool_batch(batch.id, ids, force=True)
        transaction.on_commit(
            lambda: run_structured_analysis_batch_task.delay(batch.id, ids, force_reclassify=True, max_retries=1)
        )
    return {"queued": len(ids), "batch_id": batch.id}
