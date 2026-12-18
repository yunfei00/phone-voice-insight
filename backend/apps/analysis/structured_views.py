from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from typing import Any, cast

from ai.taxonomy import load_taxonomy
from ai.validation import validate_structured_payload
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Q, QuerySet
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import ReadOnlyModelViewSet, ViewSet

from apps.accounts.ai_service import get_user_ai_provider
from apps.accounts.permissions import IsAdministrator
from apps.analysis.models import (
    AnalysisBatch,
    AnalysisBatchStatus,
    AnalysisReviewRecord,
    AnalysisRun,
    OpinionAspect,
    StructuredAnalysis,
    StructuredManualDisposition,
    StructuredPoolItem,
    StructuredRunStatus,
)
from apps.analysis.services.evidence_text import EVIDENCE_SOURCE_VERSION, build_analysis_text
from apps.analysis.services.model_pool import (
    member_status_rows,
    pool_configured,
    prepare_pool_batch,
    reset_model_statistics,
    statistics_reset_at,
)
from apps.analysis.services.raw_workbench import enqueue_raw_batches, raw_progress
from apps.analysis.services.vision_input import attachment_urls
from apps.analysis.structured_serializers import (
    AnalysisRunSerializer,
    OpinionAspectSerializer,
    ReviewCorrectionSerializer,
    StructuredAnalysisSerializer,
    StructuredBatchCreateSerializer,
    StructuredBatchSerializer,
)
from apps.analysis.tasks import (
    continue_historical_reclassification,
    dispatch_pending_structured_reviews,
    run_structured_analysis_batch_task,
)
from apps.products.models import Product
from apps.reviews.models import ReviewRecord
from apps.reviews.services.final_corpus import final_corpus_reviews, published_feedback_reviews
from apps.sources.models import DataSource


class TaxonomyViewSet(ViewSet):
    def list(self, _request: Request) -> Response:
        taxonomy = load_taxonomy()
        return Response(taxonomy.model_dump())


class StructuredRunViewSet(ReadOnlyModelViewSet):
    serializer_class = AnalysisRunSerializer
    filterset_fields = ("status", "provider", "model", "content", "batch", "is_current")
    ordering_fields = ("created_at", "completed_at", "latency_ms", "estimated_cost")

    def get_queryset(self):  # type: ignore[no-untyped-def]
        queryset = AnalysisRun.objects.select_related("content", "structured_analysis")
        if self.request.query_params.get("skipped_only") == "true":
            return queryset.filter(error_code__startswith="SKIPPED_")
        return queryset


class StructuredBatchViewSet(ViewSet):
    permission_classes = (IsAdministrator,)

    @action(detail=False, methods=("get",), url_path="reclassification-status")
    def reclassification_status(self, _request: Request) -> Response:
        """Report campaign progress over the current eligible corpus."""
        corpus = final_corpus_reviews()
        attempted = AnalysisRun.objects.filter(batch__corpus_version="structured-reclass-v2").values("content_id")
        batches = AnalysisBatch.objects.filter(corpus_version="structured-reclass-v2")
        active = batches.filter(status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING)).first()
        total = corpus.count()
        attempted_count = corpus.filter(pk__in=attempted).count()
        return Response(
            {
                "total": total,
                "attempted": attempted_count,
                "remaining": max(total - attempted_count, 0),
                "successful_batches": batches.filter(status=AnalysisBatchStatus.SUCCESS).count(),
                "failed_batches": batches.filter(
                    status__in=(AnalysisBatchStatus.FAILED, AnalysisBatchStatus.PARTIAL)
                ).count(),
                "active_batch_id": active.id if active else None,
                "latest_batch": (
                    StructuredBatchSerializer(batches.order_by("-id").first()).data if batches.exists() else None
                ),
            }
        )

    @action(detail=False, methods=("post",), url_path="reclassification-start")
    def reclassification_start(self, request: Request) -> Response:
        """Start or resume a bounded background campaign; never run the model in the HTTP request."""
        raw_chunk = request.data.get("chunk_size", 100)
        if type(raw_chunk) is not int or not 1 <= raw_chunk <= 500:
            return Response({"error_code": "INVALID_CHUNK_SIZE"}, status=400)
        active = AnalysisBatch.objects.filter(
            prompt_version="structured_analysis_v1",
            status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING),
        ).first()
        if active:
            return Response({"error_code": "ANALYSIS_ALREADY_RUNNING", "active_batch_id": active.id}, status=409)
        attempted = AnalysisRun.objects.filter(batch__corpus_version="structured-reclass-v2").values("content_id")
        if not final_corpus_reviews().exclude(pk__in=attempted).exists():
            return Response({"queued": 0, "complete": True})
        task = continue_historical_reclassification.delay(request.user.pk, raw_chunk)
        return Response({"queued": True, "celery_task_id": task.id}, status=202)

    @action(detail=False, methods=("get",), url_path="manual-queue")
    def manual_queue(self, request: Request) -> Response:
        records = StructuredManualDisposition.objects.select_related("content", "content__product").order_by(
            "-updated_at"
        )
        if value := request.query_params.get("status"):
            records = records.filter(status=value)
        rows = records[:100]
        return Response(
            {
                "count": records.count(),
                "results": [
                    {
                        "content_id": item.content_id,
                        "title": item.content.title,
                        "content": item.content.content,
                        "analysis_text": (
                            item.evidence_source_text
                            if item.evidence_source_text is not None and item.status in ("SUBMITTED", "APPROVED")
                            else build_analysis_text(
                                title=item.content.title,
                                content=item.content.content,
                                record_type=item.content.record_type,
                            )
                        ),
                        "product": item.content.product.name,
                        "source_url": item.content.source_url,
                        "status": item.status,
                        "reason": item.reason,
                        "annotation": item.annotation,
                    }
                    for item in rows
                ],
            }
        )

    @action(detail=False, methods=("post",), url_path="cancel-manual")
    def cancel_manual(self, request: Request) -> Response:
        """Withdraw an unfinished manual assignment without altering the original failed run."""
        try:
            content_id = int(str(request.data.get("content_id")))
        except (TypeError, ValueError):
            return Response({"error_code": "INVALID_CONTENT_ID"}, status=400)
        with transaction.atomic():
            item = StructuredManualDisposition.objects.select_for_update().filter(content_id=content_id).first()
            if item is None:
                return Response({"error_code": "MANUAL_RECORD_NOT_FOUND"}, status=404)
            if item.status == "APPROVED":
                return Response({"error_code": "APPROVED_CANNOT_WITHDRAW"}, status=409)
            item.delete()
        return Response({"content_id": content_id, "status": "WITHDRAWN"})

    @action(detail=False, methods=("post",), url_path="quick-exclude")
    def quick_exclude(self, request: Request) -> Response:
        """Exclude up to 100 manual-queue items without fabricating structured annotations."""
        raw_ids = request.data.get("content_ids")
        reasons = {
            "INTRO": "产品介绍 / 宣传内容",
            "OFFICIAL": "官方公告 / 活动内容",
            "IRRELEVANT": "与目标产品无关",
            "NO_EXPERIENCE": "无有效用户体验信息",
            "DUPLICATE": "重复或无意义内容",
        }
        reason_code = request.data.get("reason_code")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 100:
            return Response({"error_code": "INVALID_CONTENT_IDS"}, status=400)
        if any(type(item) is not int or item <= 0 for item in raw_ids) or len(set(raw_ids)) != len(raw_ids):
            return Response({"error_code": "INVALID_CONTENT_IDS"}, status=400)
        if reason_code not in reasons:
            return Response({"error_code": "INVALID_REASON"}, status=400)
        with transaction.atomic():
            items = list(StructuredManualDisposition.objects.select_for_update().filter(content_id__in=raw_ids))
            if len(items) != len(raw_ids):
                return Response({"error_code": "MANUAL_RECORD_NOT_FOUND"}, status=404)
            if any(item.status == "APPROVED" for item in items):
                return Response({"error_code": "APPROVED_CANNOT_EXCLUDE"}, status=409)
            for item in items:
                item.status = "EXCLUDED"
                item.reason = reasons[reason_code]
                item.handler_id = request.user.pk
                item.annotation = {}
                item.save(update_fields=("status", "reason", "handler", "annotation", "updated_at"))
        return Response({"excluded_count": len(items), "reason_code": reason_code})

    @action(detail=False, methods=("post",), url_path="undo-exclude")
    def undo_exclude(self, request: Request) -> Response:
        raw_ids = request.data.get("content_ids")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 100:
            return Response({"error_code": "INVALID_CONTENT_IDS"}, status=400)
        if any(type(item) is not int or item <= 0 for item in raw_ids) or len(set(raw_ids)) != len(raw_ids):
            return Response({"error_code": "INVALID_CONTENT_IDS"}, status=400)
        with transaction.atomic():
            items = list(StructuredManualDisposition.objects.select_for_update().filter(content_id__in=raw_ids))
            if len(items) != len(raw_ids) or any(item.status != "EXCLUDED" for item in items):
                return Response({"error_code": "NOT_EXCLUDED"}, status=409)
            for item in items:
                item.status = "IN_REVIEW"
                item.reason = ""
                item.save(update_fields=("status", "reason", "updated_at"))
        return Response({"restored_count": len(items)})

    @action(detail=False, methods=("get",), url_path="manual-dispositions")
    def manual_dispositions(self, request: Request) -> Response:
        ids = request.query_params.get("content_ids", "")
        try:
            content_ids = [int(value) for value in ids.split(",") if value.strip()][:100]
        except ValueError:
            return Response({"error_code": "INVALID_CONTENT_IDS"}, status=400)
        rows = StructuredManualDisposition.objects.filter(content_id__in=content_ids)
        return Response(
            {
                str(row.content_id): {
                    "status": row.status,
                    "reason": row.reason,
                    "failure_category": row.failure_category,
                    "annotation": row.annotation,
                }
                for row in rows
            }
        )

    @action(detail=False, methods=("post",), url_path="manual-disposition")
    def manual_disposition(self, request: Request) -> Response:
        try:
            content_id = int(str(request.data.get("content_id")))
        except (ValueError, TypeError):
            return Response({"error_code": "INVALID_CONTENT_ID"}, status=400)
        new_status = request.data.get("status")
        if new_status not in ("IN_REVIEW", "DEFERRED", "EXCLUDED", "SUBMITTED", "APPROVED"):
            return Response({"error_code": "INVALID_STATUS"}, status=400)
        if not ReviewRecord.objects.filter(pk=content_id).exists():
            return Response({"error_code": "CONTENT_NOT_FOUND"}, status=404)
        reason = str(request.data.get("reason", "")).strip()
        if new_status in ("DEFERRED", "EXCLUDED", "SUBMITTED", "APPROVED") and not reason:
            return Response({"error_code": "REASON_REQUIRED"}, status=400)
        annotation = request.data.get("annotation", {})
        if new_status == "APPROVED" and not request.user.is_staff:
            return Response({"error_code": "REVIEWER_REQUIRED"}, status=403)
        with transaction.atomic():
            content = ReviewRecord.objects.select_for_update().get(pk=content_id)
            item = StructuredManualDisposition.objects.select_for_update().filter(content_id=content_id).first()
            if new_status == "APPROVED" and (item is None or item.status != "SUBMITTED"):
                return Response({"error_code": "SUBMISSION_REQUIRED"}, status=409)
            if item is None:
                item = StructuredManualDisposition(content_id=content_id, handler_id=request.user.pk)
            if new_status in ("SUBMITTED", "APPROVED"):
                if not isinstance(annotation, dict):
                    return Response({"error_code": "ANNOTATION_REQUIRED"}, status=400)
                source_text = (
                    item.evidence_source_text
                    if item.evidence_source_text is not None and item.status in ("SUBMITTED", "APPROVED")
                    else build_analysis_text(
                        title=content.title, content=content.content, record_type=content.record_type
                    )
                )
                validation = validate_structured_payload(annotation, source_text)
                if not validation.valid or validation.payload is None:
                    return Response({"error_code": "INVALID_ANNOTATION", "errors": validation.errors}, status=400)
                item.annotation = validation.payload.model_dump(mode="json")
                item.evidence_source_text = source_text
            item.status = new_status
            item.reason = reason
            if new_status == "APPROVED":
                # Preserve failed-run history; publish a distinct MANUAL run as the current analysis.
                payload = validation.payload
                assert payload is not None
                AnalysisRun.objects.filter(content_id=content_id, is_current=True).update(is_current=False)
                manual_run = AnalysisRun.objects.create(
                    content=content,
                    status=StructuredRunStatus.SUCCEEDED,
                    provider="manual",
                    model="human-reviewed",
                    prompt_version="manual_review_v1",
                    input_hash="manual:" + str(item.pk),
                    configuration_hash="manual:" + str(item.pk) + ":" + str(timezone.now().timestamp()),
                    evidence_source_version=EVIDENCE_SOURCE_VERSION,
                    evidence_source_text=item.evidence_source_text,
                    is_current=True,
                    completed_at=timezone.now(),
                )
                analysis = StructuredAnalysis.objects.create(
                    run=manual_run,
                    content=content,
                    overall_sentiment=payload.overall_sentiment,
                    language=payload.language,
                    content_type=payload.content_type,
                    relevance=payload.relevance,
                    summary=payload.summary,
                    model_mentions=payload.model_mentions,
                    schema_valid=True,
                    review_required=False,
                )
                OpinionAspect.objects.bulk_create(
                    [OpinionAspect(analysis=analysis, **aspect.model_dump()) for aspect in payload.aspects]
                )
                item.reviewer_id = request.user.pk
                item.reviewed_at = timezone.now()
            if new_status != "APPROVED":
                item.handler_id = request.user.pk
            item.save()
        return Response({"content_id": content_id, "status": item.status, "reason": item.reason})

    def list(self, request: Request) -> Response:
        queryset = (
            AnalysisBatch.objects.filter(prompt_version="structured_analysis_v1", dry_run=False)
            .exclude(error_message__startswith="HISTORY_HIDDEN:")
            .select_related("product", "source")
        )
        if product_id := request.query_params.get("product"):
            queryset = queryset.filter(product_id=int(product_id))
        if brand_id := request.query_params.get("brand"):
            queryset = queryset.filter(product__brand_id=int(brand_id))
        if source_id := request.query_params.get("source"):
            queryset = queryset.filter(source_id=int(source_id))
        page = max(int(request.query_params.get("page", 1)), 1)
        page_size = min(max(int(request.query_params.get("page_size", 20)), 1), 100)
        start = (page - 1) * page_size
        count = queryset.count()
        return Response(
            {
                "count": count,
                "next": page + 1 if start + page_size < count else None,
                "previous": page - 1 if page > 1 else None,
                "results": StructuredBatchSerializer(queryset[start : start + page_size], many=True).data,
            }
        )

    def retrieve(self, _request: Request, pk: str | None = None) -> Response:
        assert pk is not None
        batch = AnalysisBatch.objects.select_related("product", "source").get(pk=pk)
        return Response(StructuredBatchSerializer(batch).data)

    def create(self, request: Request) -> Response:
        serializer = StructuredBatchCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        queryset = final_corpus_reviews().select_related("product", "source").order_by("id")
        if ids := values.get("content_ids"):
            queryset = queryset.filter(id__in=ids)
        if product_id := values.get("product_id"):
            queryset = queryset.filter(product_id=product_id)
        if source_id := values.get("source_id"):
            queryset = queryset.filter(source_id=source_id)
        if after := values.get("published_at_after"):
            queryset = queryset.filter(published_at__gte=after)
        if before := values.get("published_at_before"):
            queryset = queryset.filter(published_at__lte=before)
        completed_ids = AnalysisRun.objects.filter(
            status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED),
            is_current=True,
        ).values("content_id")
        if not values.get("force_reclassify"):
            queryset = queryset.exclude(id__in=completed_ids)
        # Exclude manually blocked records before applying the requested limit.
        # Otherwise a 30-item batch may start with five SKIPPED items.
        queryset = queryset.exclude(
            id__in=StructuredManualDisposition.objects.filter(status="EXCLUDED").values("content_id")
        )
        content_ids = list(queryset.values_list("id", flat=True)[: values["max_items"]])
        first = queryset.first()
        if first is None:
            return Response({"error_code": "NO_CONTENT_MATCHED"}, status=status.HTTP_400_BAD_REQUEST)
        product = Product.objects.get(pk=first.product_id)
        source = DataSource.objects.get(pk=first.source_id)
        estimated_characters = sum(
            len(text) for text in queryset.filter(id__in=content_ids).values_list("content", flat=True)
        )
        estimated_tokens = max((estimated_characters + 3) // 4, len(content_ids) * 100)
        estimated_cost = estimated_tokens * values["input_cost_per_million"] / 1_000_000
        if values["dry_run"]:
            return Response(
                {
                    "dry_run": True,
                    "preview": {
                        "matched_count": len(content_ids),
                        "estimated_tokens": estimated_tokens,
                        "estimated_cost": str(estimated_cost),
                        "cost_estimate_reliable": bool(
                            values["input_cost_per_million"] or values["output_cost_per_million"]
                        ),
                    },
                    "matched_content_ids": content_ids,
                    "batch": None,
                    "celery_task_id": None,
                },
                status=status.HTTP_200_OK,
            )
        batch = AnalysisBatch.objects.create(
            created_by=cast(User, request.user),
            product=product,
            source=source,
            corpus_version="structured-v1",
            provider="DRY_RUN" if values["dry_run"] else "USER_CONFIG",
            model_name="NOT_CALLED" if values["dry_run"] else "USER_CONFIG",
            prompt_version="structured_analysis_v1",
            requested_count=len(content_ids),
            dry_run=values["dry_run"],
            max_concurrency=values["max_concurrency"],
            requests_per_minute=values["requests_per_minute"],
            token_limit=values.get("token_limit"),
            cost_budget=values.get("cost_budget"),
            estimated_cost=estimated_cost,
            input_cost_per_million=values["input_cost_per_million"],
            output_cost_per_million=values["output_cost_per_million"],
            total_tokens=estimated_tokens,
            status=AnalysisBatchStatus.SUCCESS if values["dry_run"] else AnalysisBatchStatus.PENDING,
            finished_at=timezone.now() if values["dry_run"] else None,
        )
        celery_task_id = None
        if not values["dry_run"]:
            prepare_pool_batch(
                batch.id, content_ids, force=values.get("force_reclassify", False), max_retries=values["max_retries"]
            )
            batch.refresh_from_db()
            result = run_structured_analysis_batch_task.delay(
                batch.id,
                content_ids,
                max_retries=values["max_retries"],
                force_reclassify=values.get("force_reclassify", False),
            )
            celery_task_id = result.id
        return Response(
            {
                "batch": StructuredBatchSerializer(batch).data,
                "celery_task_id": celery_task_id,
                "dry_run": values["dry_run"],
                "matched_content_ids": content_ids,
            },
            status=status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=("get",), url_path="model-pool")
    def model_pool(self, request: Request) -> Response:
        reset_at = statistics_reset_at()
        historical = request.query_params.get("scope") == "history"
        return Response(
            {
                "models": member_status_rows(since=None if historical else reset_at),
                "reset_at": reset_at,
            }
        )

    @action(detail=False, methods=("post",), url_path="reset-model-statistics")
    def reset_statistics(self, _request: Request) -> Response:
        return Response({"reset_at": reset_model_statistics()})

    @staticmethod
    def _raw_scope(values: Any) -> tuple[int | None, int | None]:
        from rest_framework.exceptions import ValidationError

        result: list[int | None] = []
        for field in ("product_id", "brand_id"):
            value = values.get(field)
            if value is None or value == "":
                result.append(None)
                continue
            try:
                parsed = int(str(value))
                if parsed <= 0:
                    raise ValueError
            except (ValueError, TypeError) as exc:
                raise ValidationError({field: "无效的分析范围"}) from exc
            result.append(parsed)
        return result[0], result[1]

    @action(detail=False, methods=("get",), url_path="raw-progress")
    def raw_workbench_progress(self, request: Request) -> Response:
        product_id, brand_id = self._raw_scope(request.query_params)
        return Response(raw_progress(product_id, brand_id))

    @action(detail=False, methods=("post",), url_path="start-raw")
    def start_raw(self, request: Request) -> Response:
        product_id, brand_id = self._raw_scope(request.data)
        result = enqueue_raw_batches(cast(User, request.user).pk, product_id=product_id, brand_id=brand_id)
        if result.get("error_code"):
            return Response(result, status=400 if result["error_code"] == "AI_NOT_CONFIGURED" else 409)
        return Response(result, status=202 if result["queued"] else 200)

    @action(detail=False, methods=("get",), url_path="progress")
    def progress(self, request: Request) -> Response:
        raw_product = request.query_params.get("product_id")
        try:
            product_id = int(raw_product or "")
            if product_id <= 0:
                raise ValueError
        except ValueError:
            return Response({"error_code": "PRODUCT_REQUIRED"}, status=status.HTTP_400_BAD_REQUEST)
        corpus = final_corpus_reviews().filter(product_id=product_id)
        completed = AnalysisRun.objects.filter(
            content_id__in=corpus.values("id"),
            is_current=True,
            status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED),
        ).values("content_id")
        manual = StructuredManualDisposition.objects.filter(
            content_id__in=corpus.values("id"),
            status__in=("EXCLUDED", "APPROVED", "DEFERRED", "SUBMITTED", "IN_REVIEW"),
        ).values("content_id")
        pending = corpus.exclude(id__in=completed).exclude(id__in=manual)
        remaining = pending.count()
        ai_completed = corpus.filter(id__in=completed).count()
        manual_handled = (
            corpus.exclude(id__in=completed)
            .filter(
                id__in=StructuredManualDisposition.objects.filter(
                    status__in=("EXCLUDED", "APPROVED"),
                ).values("content_id")
            )
            .count()
        )
        manual_pending = (
            corpus.exclude(id__in=completed)
            .filter(
                id__in=StructuredManualDisposition.objects.filter(
                    status__in=("IN_REVIEW", "SUBMITTED", "DEFERRED")
                ).values("content_id")
            )
            .count()
        )
        manual_excluded = (
            corpus.exclude(id__in=completed)
            .filter(id__in=StructuredManualDisposition.objects.filter(status="EXCLUDED").values("content_id"))
            .count()
        )
        active = (
            AnalysisBatch.objects.filter(
                created_by=cast(User, request.user),
                product_id=product_id,
                prompt_version="structured_analysis_v1",
                status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING),
            )
            .order_by("-id")
            .first()
        )
        latest = (
            AnalysisBatch.objects.filter(
                created_by=cast(User, request.user), product_id=product_id, prompt_version="structured_analysis_v1"
            )
            .order_by("-id")
            .first()
        )
        return Response(
            {
                "total": corpus.count(),
                "completed": ai_completed + manual_handled,
                "ai_completed": ai_completed,
                "manual_handled": manual_handled,
                "manual_excluded": manual_excluded,
                "manual_pending": manual_pending,
                "remaining": remaining,
                "active": active is not None,
                "batch": StructuredBatchSerializer(active or latest).data if (active or latest) else None,
            }
        )

    @action(detail=False, methods=("post",), url_path="retry-remaining")
    def retry_remaining(self, request: Request) -> Response:
        """Explicitly retry every unfinished corpus item, including previous failures."""
        product_id = request.data.get("product_id")
        if not isinstance(product_id, int) or product_id <= 0:
            return Response({"error_code": "PRODUCT_REQUIRED"}, status=status.HTTP_400_BAD_REQUEST)
        user = cast(User, request.user)
        lock_key = f"structured-dispatch:{user.pk}:{product_id}"
        if not cache.add(lock_key, "1", timeout=240):
            return Response({"error_code": "DISPATCH_BUSY"}, status=status.HTTP_409_CONFLICT)
        try:
            if AnalysisBatch.objects.filter(
                created_by=user,
                prompt_version="structured_analysis_v1",
                status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING),
            ).exists():
                return Response({"error_code": "ANALYSIS_ALREADY_RUNNING"}, status=status.HTTP_409_CONFLICT)
            try:
                provider = None if pool_configured() else get_user_ai_provider(user)
            except Exception:
                return Response({"error_code": "AI_NOT_CONFIGURED"}, status=status.HTTP_400_BAD_REQUEST)
            completed = AnalysisRun.objects.filter(
                is_current=True,
                status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED),
            ).values("content_id")
            corpus = (
                final_corpus_reviews()
                .filter(product_id=product_id)
                .exclude(pk__in=completed)
                .exclude(pk__in=StructuredManualDisposition.objects.values("content_id"))
            )
            source_ids = list(corpus.order_by().values_list("source_id", flat=True).distinct())
            queued = 0
            batch_ids = []
            for source_id in source_ids:
                ids = list(corpus.filter(source_id=source_id).order_by("id").values_list("id", flat=True))
                if not ids:
                    continue
                batch = AnalysisBatch.objects.create(
                    created_by=user,
                    product_id=product_id,
                    source_id=source_id,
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
                    run_structured_analysis_batch_task.delay(batch.id, ids)
                except Exception as exc:
                    batch.status = AnalysisBatchStatus.FAILED
                    batch.error_message = f"TASK_DISPATCH_FAILED: {type(exc).__name__}: {exc}"[:1000]
                    batch.finished_at = timezone.now()
                    batch.save(update_fields=("status", "error_message", "finished_at", "updated_at"))
                    continue
                queued += len(ids)
                batch_ids.append(batch.id)
            return Response(
                {"queued": queued, "batch_ids": batch_ids},
                status=status.HTTP_202_ACCEPTED if queued else status.HTTP_200_OK,
            )
        finally:
            cache.delete(lock_key)

    @action(detail=False, methods=("post",), url_path="run-all")
    def run_all(self, request: Request) -> Response:
        product_id = request.data.get("product_id")
        if not isinstance(product_id, int) or product_id <= 0:
            return Response({"error_code": "PRODUCT_REQUIRED"}, status=status.HTTP_400_BAD_REQUEST)
        result = dispatch_pending_structured_reviews(request.user.pk, product_id)
        if result.get("locked"):
            return Response({"error_code": "DISPATCH_BUSY"}, status=status.HTTP_409_CONFLICT)
        if result.get("active_batch_id"):
            return Response(
                {"error_code": "ANALYSIS_ALREADY_RUNNING", "batch_id": result["active_batch_id"]},
                status=status.HTTP_409_CONFLICT,
            )
        if result.get("error_code"):
            return Response(result, status=status.HTTP_400_BAD_REQUEST)
        return Response(result, status=status.HTTP_202_ACCEPTED if result.get("batch_id") else status.HTTP_200_OK)

    def destroy(self, _request: Request, pk: str | None = None) -> Response:
        """Remove completed task history while preserving analysis runs and results."""
        from django.db import transaction

        assert pk is not None
        with transaction.atomic():
            batch = AnalysisBatch.objects.select_for_update().get(pk=pk)
            if batch.status == AnalysisBatchStatus.RUNNING:
                return Response({"error_code": "ACTIVE_BATCH_CANNOT_DELETE"}, status=409)
            if batch.status in (AnalysisBatchStatus.PENDING, AnalysisBatchStatus.PAUSED):
                batch.status = AnalysisBatchStatus.CANCELLED
                batch.finished_at = timezone.now()
                batch.save(update_fields=("status", "finished_at", "updated_at"))
            if batch.corpus_version == "structured-reclass-v2" or batch.corpus_version.startswith("raw-"):
                # Preserve the batch-to-run link used by the reclassification
                # progress query; hide only the task-center history row.
                if not batch.error_message.startswith("HISTORY_HIDDEN:"):
                    batch.error_message = "HISTORY_HIDDEN:" + batch.error_message
                    batch.save(update_fields=("error_message", "updated_at"))
            else:
                batch.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=("post",))
    def cancel(self, _request: Request, pk: str | None = None) -> Response:
        assert pk is not None
        batch = AnalysisBatch.objects.get(pk=pk)
        AnalysisBatch.objects.filter(
            pk=pk, status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING, AnalysisBatchStatus.PAUSED)
        ).update(
            status=AnalysisBatchStatus.CANCELLED,
            cancelled_at=timezone.now(),
            finished_at=timezone.now(),
            updated_at=timezone.now(),
        )
        batch.refresh_from_db()
        return Response(StructuredBatchSerializer(batch).data)

    @action(detail=True, methods=("post",))
    def pause(self, _request: Request, pk: str | None = None) -> Response:
        assert pk is not None
        batch = AnalysisBatch.objects.get(pk=pk)
        AnalysisBatch.objects.filter(
            pk=pk, status__in=(AnalysisBatchStatus.PENDING, AnalysisBatchStatus.RUNNING)
        ).update(status=AnalysisBatchStatus.PAUSED, updated_at=timezone.now())
        batch.refresh_from_db()
        return Response(StructuredBatchSerializer(batch).data)

    @action(detail=True, methods=("post",))
    def resume(self, _request: Request, pk: str | None = None) -> Response:
        assert pk is not None
        batch = AnalysisBatch.objects.get(pk=pk)
        if batch.status != AnalysisBatchStatus.PAUSED:
            return Response({"error_code": "BATCH_NOT_PAUSED"}, status=status.HTTP_409_CONFLICT)
        if batch.pool_initialized:
            batch.status = AnalysisBatchStatus.PENDING
            batch.finished_at = None
            batch.save(update_fields=("status", "finished_at", "updated_at"))
            result = run_structured_analysis_batch_task.delay(batch.id, [])
            return Response({"batch": StructuredBatchSerializer(batch).data, "celery_task_id": result.id})
        processed = AnalysisRun.objects.filter(batch=batch).values_list("content_id", flat=True)
        remaining_ids = list(
            ReviewRecord.objects.filter(product=batch.product, source=batch.source)
            .exclude(id__in=processed)
            .values_list("id", flat=True)[: max(batch.requested_count - batch.success_count - batch.failed_count, 0)]
        )
        batch.status = AnalysisBatchStatus.PENDING
        batch.save()
        result = run_structured_analysis_batch_task.delay(batch.id, remaining_ids)
        return Response({"batch": StructuredBatchSerializer(batch).data, "celery_task_id": result.id})

    @action(detail=True, methods=("post",), url_path="retry-failed")
    def retry_failed(self, _request: Request, pk: str | None = None) -> Response:
        assert pk is not None
        with transaction.atomic():
            original = AnalysisBatch.objects.select_for_update().get(pk=pk)
            if original.status in (
                AnalysisBatchStatus.PENDING,
                AnalysisBatchStatus.RUNNING,
                AnalysisBatchStatus.PAUSED,
            ):
                return Response({"error_code": "BATCH_BUSY"}, status=status.HTTP_409_CONFLICT)
            manual_ids = StructuredManualDisposition.objects.values("content_id")
            if original.pool_initialized:
                items = original.pool_items.filter(status="FAILED").exclude(content_id__in=manual_ids)
                failed_ids = list(items.values_list("content_id", flat=True))
                if not failed_ids:
                    return Response({"error_code": "NO_FAILED_ITEMS"}, status=status.HTTP_409_CONFLICT)
                changed = []
                for item in items.select_related("content").iterator(chunk_size=500):
                    prefer_vision = bool(attachment_urls(item.content.raw_data))
                    if item.prefer_vision != prefer_vision:
                        item.prefer_vision = prefer_vision
                        changed.append(item)
                    if len(changed) >= 500:
                        StructuredPoolItem.objects.bulk_update(changed, ["prefer_vision"])
                        changed.clear()
                if changed:
                    StructuredPoolItem.objects.bulk_update(changed, ["prefer_vision"])
                items.update(status="PENDING", quality_failures=0, attempted_members=[], error_code="")
                original.failed_count = max(0, original.failed_count - len(failed_ids))
                original.save(update_fields=("failed_count", "updated_at"))
            else:
                failed_ids = list(
                    AnalysisRun.objects.filter(batch=original, is_current=True, status=StructuredRunStatus.FAILED)
                    .exclude(content_id__in=manual_ids)
                    .order_by("content_id")
                    .values_list("content_id", flat=True)
                    .distinct()
                )
            if not failed_ids:
                return Response({"error_code": "NO_FAILED_ITEMS"}, status=status.HTTP_409_CONFLICT)
            original.retry_count += 1
            original.status = AnalysisBatchStatus.PENDING
            original.finished_at = None
            original.error_message = ""
            original.save(update_fields=("retry_count", "status", "finished_at", "error_message", "updated_at"))
            batch_id = original.id
        try:
            result = run_structured_analysis_batch_task.delay(batch_id, failed_ids, retry_failed=True)
        except Exception as exc:
            AnalysisBatch.objects.filter(pk=batch_id, status=AnalysisBatchStatus.PENDING).update(
                status=AnalysisBatchStatus.FAILED,
                error_message=f"TASK_DISPATCH_FAILED: {type(exc).__name__}"[:1000],
                finished_at=timezone.now(),
            )
            return Response({"error_code": "TASK_DISPATCH_FAILED"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        original.refresh_from_db()
        return Response(
            {"batch": StructuredBatchSerializer(original).data, "celery_task_id": result.id},
            status=status.HTTP_202_ACCEPTED,
        )


class StructuredAnalysisViewSet(ReadOnlyModelViewSet):
    serializer_class = StructuredAnalysisSerializer
    search_fields = ("summary", "content__title", "content__content", "aspects__evidence_text")
    ordering_fields = ("created_at", "updated_at")

    def get_queryset(self):  # type: ignore[no-untyped-def]
        queryset = (
            StructuredAnalysis.objects.select_related("run", "content", "content__product", "content__source")
            .prefetch_related("aspects", "review_history__reviewer")
            .filter(run__is_current=True)
        )
        params = self.request.query_params
        if value := params.get("product"):
            queryset = queryset.filter(content__product_id=int(value))
        if value := params.get("brand"):
            queryset = queryset.filter(content__product__brand_id=int(value))
        if value := params.get("source"):
            queryset = queryset.filter(content__source_id=int(value))
        if value := params.get("aspect_code"):
            queryset = queryset.filter(aspects__aspect_code=value)
        if value := params.get("topic_code"):
            queryset = queryset.filter(aspects__topic_code=value)
        if value := params.get("sentiment"):
            queryset = queryset.filter(aspects__sentiment=value)
        if value := params.get("review_required"):
            queryset = queryset.filter(review_required=value.lower() == "true")
        return queryset.distinct()

    @action(detail=True, methods=("post",), url_path="review")
    def review(self, request: Request, pk: str | None = None) -> Response:
        del pk
        analysis = self.get_object()
        serializer = ReviewCorrectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        source_text = analysis.run.evidence_source_text
        if source_text is None:
            # Legacy body coordinates are unchanged because the title is appended, not prepended.
            source_text = build_analysis_text(
                title=analysis.content.title, content=analysis.content.content, record_type=analysis.content.record_type
            )
        result = validate_structured_payload(serializer.validated_data["corrected_result"], source_text)
        if not result.valid or result.payload is None:
            return Response({"errors": result.errors}, status=status.HTTP_400_BAD_REQUEST)
        payload = result.payload
        original = _analysis_payload(analysis)
        with transaction.atomic():
            AnalysisReviewRecord.objects.create(
                analysis=analysis,
                original_result=original,
                corrected_result=payload.model_dump(),
                reviewer=cast(User, request.user),
                review_reason=serializer.validated_data.get("review_reason", ""),
                reviewed_at=timezone.now(),
            )
            for field in ("overall_sentiment", "language", "content_type", "relevance", "summary", "model_mentions"):
                setattr(analysis, field, getattr(payload, field))
            analysis.review_required = False
            analysis.schema_valid = True
            analysis.save()
            analysis.aspects.all().delete()
            OpinionAspect.objects.bulk_create(
                [OpinionAspect(analysis=analysis, **item.model_dump()) for item in payload.aspects]
            )
            analysis.run.status = StructuredRunStatus.SUCCEEDED
            analysis.run.evidence_source_version = EVIDENCE_SOURCE_VERSION
            analysis.run.evidence_source_text = source_text
            analysis.run.save(update_fields=("status", "evidence_source_version", "evidence_source_text", "updated_at"))
        return Response(StructuredAnalysisSerializer(self.get_object()).data)

    @action(detail=False, methods=("get",), url_path="communication")
    def communication(self, request: Request) -> Response:
        """Full-corpus communication metrics, never sampled from a paginated UI response."""
        analyses = StructuredAnalysis.objects.filter(
            run__is_current=True,
            run__status=StructuredRunStatus.SUCCEEDED,
            schema_valid=True,
            review_required=False,
            content_id__in=published_feedback_reviews().values("pk"),
        )
        analyses = analyses.filter(content__product__is_active=True, content__product__show_in_dashboard=True)
        if product := request.query_params.get("product"):
            try:
                analyses = analyses.filter(content__product_id=int(product))
            except (TypeError, ValueError):
                return Response({"error_code": "INVALID_PRODUCT"}, status=400)
        start_raw = request.query_params.get("start_date")
        end_raw = request.query_params.get("end_date")
        try:
            start_date = date.fromisoformat(start_raw) if start_raw else None
            end_date = date.fromisoformat(end_raw) if end_raw else None
        except ValueError:
            return Response({"error_code": "INVALID_DATE_RANGE"}, status=400)
        if start_date and end_date and start_date > end_date:
            return Response({"error_code": "INVALID_DATE_RANGE"}, status=400)
        if start_date:
            analyses = analyses.filter(content__published_at__date__gte=start_date)
        if end_date:
            analyses = analyses.filter(content__published_at__date__lte=end_date)
        aspects = OpinionAspect.objects.filter(analysis__in=analyses, aspect_code="NET")
        total = aspects.values("analysis__content_id").distinct().count()
        negatives = aspects.filter(sentiment="NEGATIVE")
        negative_total = negatives.values("analysis__content_id").distinct().count()
        categories = list(
            negatives.values("topic_code")
            .annotate(count=Count("analysis__content_id", distinct=True))
            .order_by("-count", "topic_code")
        )
        trend = list(
            negatives.annotate(day=TruncDate("analysis__content__published_at"))
            .exclude(day__isnull=True)
            .values("day")
            .annotate(count=Count("analysis__content_id", distinct=True))
            .order_by("day")
        )
        products = list(
            negatives.values("analysis__content__product__name")
            .annotate(count=Count("analysis__content_id", distinct=True))
            .order_by("-count")
        )
        raw_page = request.query_params.get("page", "1")
        raw_page_size = request.query_params.get("page_size", "20")
        try:
            page = int(raw_page)
            page_size = int(raw_page_size)
        except (TypeError, ValueError):
            return Response({"error_code": "INVALID_PAGINATION"}, status=400)
        if page < 1 or page_size < 1:
            return Response({"error_code": "INVALID_PAGINATION"}, status=400)
        page_size = min(page_size, 100)

        selected_topic = request.query_params.get("topic", "").strip()
        evidence_query = negatives.filter(topic_code=selected_topic) if selected_topic else negatives
        evidence_count = evidence_query.count()
        total_pages = (evidence_count + page_size - 1) // page_size
        offset = (page - 1) * page_size
        evidence_results = list(
            evidence_query.select_related("analysis__content", "analysis__content__product")
            .order_by("-analysis__content__published_at", "-id")
            .values(
                "analysis__content_id",
                "analysis__content__product__name",
                "analysis__content__source_url",
                "topic_code",
                "severity",
                "evidence_text",
                "sentiment",
            )[offset : offset + page_size]
        )
        evidence = {
            "count": evidence_count,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "next": page + 1 if page < total_pages else None,
            "previous": page - 1 if page > 1 and evidence_count else None,
            "results": evidence_results,
        }
        return Response(
            {
                "disclaimer": "论坛反馈占比不等于真实设备故障率。仅统计已审核通过的当前有效结构化分析",
                "content_count": total,
                "negative_content_count": negative_total,
                "categories": categories,
                "trend": trend,
                "products": products,
                "evidence": evidence,
            }
        )

    @action(detail=False, methods=("get",), url_path="quality")
    def quality(self, request: Request) -> Response:
        runs = AnalysisRun.objects.filter(is_current=True)
        analyses = StructuredAnalysis.objects.filter(run__is_current=True)
        if product_id := request.query_params.get("product"):
            runs = runs.filter(content__product_id=int(product_id))
            analyses = analyses.filter(content__product_id=int(product_id))
        if brand_id := request.query_params.get("brand"):
            runs = runs.filter(content__product__brand_id=int(brand_id))
            analyses = analyses.filter(content__product__brand_id=int(brand_id))
        if source_id := request.query_params.get("source"):
            runs = runs.filter(content__source_id=int(source_id))
            analyses = analyses.filter(content__source_id=int(source_id))
        total = runs.count()
        successful = runs.filter(
            status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED)
        ).count()
        schema_valid = analyses.filter(schema_valid=True).count()
        error_distribution = list(
            runs.filter(status=StructuredRunStatus.FAILED)
            .values("error_code")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        model_comparison = list(
            runs.values("provider", "model")
            .annotate(
                total=Count("id"),
                successful=Count(
                    "id",
                    filter=Q(status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED)),
                ),
            )
            .order_by("provider", "model")
        )
        return Response(
            {
                "total_runs": total,
                "successful_runs": successful,
                "success_rate": successful / total if total else None,
                "schema_valid_rate": schema_valid / successful if successful else None,
                "review_required": StructuredManualDisposition.objects.filter(
                    status__in=("IN_REVIEW", "SUBMITTED"),
                    **({"content__product_id": int(product_id)} if product_id else {}),
                    **({"content__product__brand_id": int(brand_id)} if brand_id else {}),
                    **({"content__source_id": int(source_id)} if source_id else {}),
                ).count(),
                "human_evaluation_status": "NOT_EVALUATED",
                "accuracy_metrics": None,
                "error_distribution": error_distribution,
                "model_comparison": model_comparison,
            }
        )

    @action(detail=False, methods=("get",), url_path="aggregates")
    def aggregates(self, request: Request) -> Response:
        del request
        analyses = self.get_queryset().filter(
            run__is_current=True,
            run__status=StructuredRunStatus.SUCCEEDED,
            schema_valid=True,
            review_required=False,
            content_id__in=published_feedback_reviews().values("pk"),
        )
        aspects = OpinionAspect.objects.filter(analysis__in=analyses)
        by_domain = list(aspects.values("aspect_code").annotate(count=Count("id")).order_by("-count"))
        by_topic = list(aspects.values("topic_code").annotate(count=Count("id")).order_by("-count"))
        by_sentiment = list(aspects.values("sentiment").annotate(count=Count("id")).order_by("-count"))
        by_severity = list(aspects.values("severity").annotate(count=Count("id")).order_by("-count"))
        needs = list(
            aspects.filter(intent="SUGGESTION").values("topic_code").annotate(count=Count("id")).order_by("-count")[:20]
        )
        competitors = Counter(
            product
            for products in aspects.exclude(compared_products=[]).values_list("compared_products", flat=True)
            for product in products
        )
        trend = list(
            aspects.annotate(day=TruncDate("analysis__content__published_at"))
            .values("day", "sentiment")
            .annotate(count=Count("id"))
            .order_by("day", "sentiment")
        )
        product_comparison = list(
            aspects.values("analysis__content__product__name", "topic_code")
            .annotate(content_count=Count("analysis__content_id", distinct=True), opinion_count=Count("id"))
            .order_by("analysis__content__product__name", "-opinion_count")
        )
        version_association = list(
            aspects.exclude(analysis__content__software_version="")
            .values("analysis__content__software_version", "topic_code")
            .annotate(count=Count("id"))
            .order_by("-count")[:100]
        )
        totals = aspects.aggregate(
            content_count=Count("analysis__content_id", distinct=True),
            opinion_count=Count("id"),
        )
        return Response(
            {
                "disclaimer": "论坛反馈占比不等于真实设备故障率",
                "content_count": totals["content_count"],
                "opinion_count": totals["opinion_count"],
                "independent_user_count": None,
                "independent_user_count_reason": "原始数据没有稳定个人标识 不能伪造独立用户数",
                "domain_distribution": by_domain,
                "topic_distribution": by_topic,
                "sentiment_distribution": by_sentiment,
                "severity_distribution": by_severity,
                "requirement_ranking": needs,
                "competitor_mentions": [{"product": key, "count": value} for key, value in competitors.most_common()],
                "sentiment_trend": trend,
                "product_issue_comparison": product_comparison,
                "system_version_association": version_association,
                "high_frequency_clusters": by_topic[:20],
                "anomaly_candidates": _anomalies(aspects),
            }
        )


def _analysis_payload(analysis: StructuredAnalysis) -> dict[str, Any]:
    return {
        "schema_version": analysis.run.schema_version,
        "taxonomy_version": analysis.run.taxonomy_version,
        "overall_sentiment": analysis.overall_sentiment,
        "language": analysis.language,
        "content_type": analysis.content_type,
        "relevance": analysis.relevance,
        "summary": analysis.summary,
        "model_mentions": analysis.model_mentions,
        "aspects": [
            {
                key: value
                for key, value in dict(OpinionAspectSerializer(item).data).items()
                if key not in {"id", "analysis"}
            }
            for item in analysis.aspects.all()
        ],
    }


def _anomalies(aspects: QuerySet[OpinionAspect]) -> list[dict[str, Any]]:
    now = timezone.now()
    recent_start = now - timedelta(days=7)
    baseline_start = recent_start - timedelta(days=28)
    candidates: list[dict[str, Any]] = []
    topic_windows = (
        aspects.values("topic_code")
        .annotate(
            recent=Count(
                "id",
                filter=Q(analysis__content__published_at__gte=recent_start),
            ),
            baseline=Count(
                "id",
                filter=Q(
                    analysis__content__published_at__gte=baseline_start,
                    analysis__content__published_at__lt=recent_start,
                ),
            ),
        )
        .order_by("topic_code")
    )
    for row in topic_windows:
        topic = row["topic_code"]
        recent = row["recent"]
        baseline = row["baseline"]
        expected = baseline / 4
        if recent >= 5 and recent >= max(expected * 2, 5):
            candidates.append(
                {
                    "topic_code": topic,
                    "observed_7d": recent,
                    "baseline_28d": baseline,
                    "expected_7d": expected,
                    "reason": "近7天数量至少5且达到历史周均的2倍",
                }
            )
    return candidates
