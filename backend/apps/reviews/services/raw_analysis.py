"""Separate AI input coverage from published user feedback semantics."""

from django.db.models import Count, QuerySet

from apps.analysis.models import (
    AnalysisRun,
    StructuredAnalysis,
    StructuredManualDisposition,
    StructuredPoolItem,
    StructuredRunStatus,
)
from apps.reviews.models import ReviewRecord


def raw_analysis_reviews() -> QuerySet[ReviewRecord]:
    """Every stored original record, regardless of historical rule/AI governance."""
    return ReviewRecord.objects.all()


def pending_raw_reviews() -> QuerySet[ReviewRecord]:
    completed = AnalysisRun.objects.filter(
        is_current=True,
        status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED),
    ).values("content_id")
    return raw_analysis_reviews().exclude(pk__in=completed).exclude(
        pk__in=StructuredManualDisposition.objects.filter(status="EXCLUDED").values("content_id")
    )


def ai_feedback_reviews() -> QuerySet[ReviewRecord]:
    """Only AI-classified relevant user feedback contributes to published metrics."""
    accepted = StructuredAnalysis.objects.filter(
        run__is_current=True,
        run__status=StructuredRunStatus.SUCCEEDED,
        schema_valid=True,
        review_required=False,
        relevance__in=("RELEVANT", "PARTIAL"),
        content__is_official=False,
    ).exclude(content_type="OFFICIAL_REPLY").values("content_id")
    return raw_analysis_reviews().filter(pk__in=accepted).exclude(
        pk__in=StructuredManualDisposition.objects.filter(status="EXCLUDED").values("content_id")
    )


def automatic_raw_candidates() -> QuerySet[ReviewRecord]:
    """Unfinished rows remain visible; exhausted attempts require an explicit retry."""
    exhausted = StructuredPoolItem.objects.filter(
        status="FAILED", batch__corpus_version="raw-auto-v1"
    ).values("content_id")
    failed = (
        AnalysisRun.objects.filter(status=StructuredRunStatus.FAILED, batch__corpus_version="raw-auto-v1")
        .values("content_id")
        .annotate(attempts=Count("id"))
        .filter(attempts__gte=3)
        .values("content_id")
    )
    queued = StructuredPoolItem.objects.filter(
        status__in=("PENDING", "RUNNING"), batch__status__in=("PENDING", "RUNNING", "PAUSED")
    ).values("content_id")
    return pending_raw_reviews().exclude(pk__in=exhausted).exclude(pk__in=failed).exclude(pk__in=queued)
