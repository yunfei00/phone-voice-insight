"""Canonical, deduplicated AI-governed corpus selection."""

from django.db.models import OuterRef, Q, QuerySet, Subquery

from apps.analysis.models import AnalysisRun, StructuredAnalysis, StructuredManualDisposition, StructuredRunStatus
from apps.reviews.models import GovernanceAIReview, ReviewQuality, ReviewRecord


def final_corpus_reviews() -> QuerySet[ReviewRecord]:
    """Only records whose latest governance decision accepts eligible content.

    A later rejection, uncertainty or error invalidates an earlier acceptance.
    """
    latest = (
        GovernanceAIReview.objects.filter(quality_id=OuterRef("pk")).order_by("-created_at", "-pk").values("status")[:1]
    )
    quality_ids = (
        ReviewQuality.objects.filter(eligible_for_ai=True, is_official_content=False)
        .annotate(latest_governance_status=Subquery(latest))
        .filter(latest_governance_status=GovernanceAIReview.Status.ACCEPTED)
        .values("review_id")
    )
    return ReviewRecord.objects.filter(pk__in=quality_ids)


def raw_ai_completed_ids() -> QuerySet:
    return AnalysisRun.objects.filter(
        is_current=True,
        batch__corpus_version__startswith="raw-",
        status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED),
    ).values("content_id")


def raw_ai_feedback_ids() -> QuerySet:
    return (
        StructuredAnalysis.objects.filter(
            run__is_current=True,
            run__batch__corpus_version__startswith="raw-",
            run__status=StructuredRunStatus.SUCCEEDED,
            schema_valid=True,
            review_required=False,
            relevance__in=("RELEVANT", "PARTIAL"),
            content__is_official=False,
        )
        .exclude(content_type="OFFICIAL_REPLY")
        .exclude(content_id__in=StructuredManualDisposition.objects.filter(status="EXCLUDED").values("content_id"))
        .values("content_id")
    )


def published_feedback_reviews() -> QuerySet[ReviewRecord]:
    """Legacy published results stay intact; raw AI judgments replace old gates for new runs."""
    legacy = final_corpus_reviews().exclude(pk__in=raw_ai_completed_ids()).values("pk")
    return ReviewRecord.objects.filter(Q(pk__in=legacy) | Q(pk__in=raw_ai_feedback_ids()))


def report_feedback_reviews() -> QuerySet[ReviewRecord]:
    """Match the dashboard's legacy count until a record receives a raw AI decision."""
    legacy = (
        ReviewQuality.objects.filter(eligible_for_ai=True, is_official_content=False)
        .exclude(review_id__in=raw_ai_completed_ids())
        .values("review_id")
    )
    return ReviewRecord.objects.filter(Q(pk__in=legacy) | Q(pk__in=raw_ai_feedback_ids()))
