from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from apps.analysis.models import (
    AnalysisBatch,
    AnalysisRun,
    StructuredAnalysis,
    StructuredPoolItem,
    StructuredPoolMember,
)
from apps.assistant.models import AssistantModelProfile
from apps.products.models import Brand, Product
from apps.reviews.models import ReviewQuality, ReviewRecord
from apps.reviews.services.final_corpus import published_feedback_reviews, report_feedback_reviews
from apps.sources.models import DataSource, SourceTarget

BASE = "/api/v1/structured-batches/"


@pytest.mark.django_db
def test_raw_workbench_admits_every_unfinished_record(
    api_client: APIClient,
    product: Product,
    source: DataSource,
    source_target: SourceTarget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = get_user_model().objects.get(username="test-admin")
    model = AssistantModelProfile.objects.create(user=user, name="AI", provider="fake", model="fake-v1")
    StructuredPoolMember.objects.create(profile=model)
    brand = Brand.objects.create(name="Other brand", code="OTHER-RAW")
    other = Product.objects.create(brand=brand, name="Other phone", normalized_name="OTHER_RAW")
    target = SourceTarget.objects.create(source=source, product=other, name="Other", target_type="PRODUCT")

    def make_review(key: str, phone: Product, entry: SourceTarget) -> ReviewRecord:
        return ReviewRecord.objects.create(
            source=source,
            source_target=entry,
            product=phone,
            external_id=key,
            record_type="THREAD",
            content="Feedback " + key,
            content_hash=key,
            collected_at=timezone.now(),
        )

    excluded = make_review("excluded", product, source_target)
    failed = make_review("failed", product, source_target)
    done = make_review("done", product, source_target)
    new = make_review("new", other, target)
    ReviewQuality.objects.create(
        review=excluded,
        eligible_for_ai=False,
        normalized_text=excluded.content,
        processor_version="legacy",
        processed_at=timezone.now(),
    )
    for review, run_status in ((done, "SUCCEEDED"), (failed, "FAILED")):
        AnalysisRun.objects.create(
            content=review,
            status=run_status,
            provider="fake",
            model="fake-v1",
            input_hash=review.content_hash,
            configuration_hash="test",
        )

    response = api_client.get(f"{BASE}raw-progress/")
    assert response.status_code == 200
    assert response.data["total"] == 4
    assert response.data["ai_completed"] == 1
    assert response.data["remaining"] == 3
    assert response.data["failed_pending"] == 1
    assert api_client.get(f"{BASE}raw-progress/", {"brand_id": brand.pk}).data["total"] == 1

    queued: list[int] = []
    monkeypatch.setattr("apps.analysis.tasks.run_structured_pool_cycle.delay", queued.append)
    response = api_client.post(f"{BASE}start-raw/", {"product_id": product.pk}, format="json")
    assert response.status_code == 202, response.data
    assert response.data["queued"] == 2
    batch_id = response.data["batch_ids"][0]
    assert set(StructuredPoolItem.objects.filter(batch_id=batch_id).values_list("content_id", flat=True)) == {
        excluded.pk,
        failed.pk,
    }
    assert api_client.post(f"{BASE}start-raw/", {}, format="json").status_code == 409
    # Simulate a completed successful raw analysis and prove it is not queued again.
    batch = AnalysisBatch.objects.get(pk=batch_id)
    batch.status = "SUCCESS"
    batch.save(update_fields=("status",))
    for review in (excluded, failed):
        AnalysisRun.objects.filter(content=review).update(is_current=False)
        run = AnalysisRun.objects.create(
            content=review,
            batch=batch,
            status="SUCCEEDED",
            provider="fake",
            model="fake-v1",
            input_hash=review.content_hash,
            configuration_hash="raw-test",
        )
        StructuredAnalysis.objects.create(
            run=run,
            content=review,
            overall_sentiment="NEGATIVE",
            language="zh-CN",
            content_type="COMMUNITY_THREAD",
            relevance="RELEVANT",
            schema_valid=True,
        )
    assert published_feedback_reviews().filter(pk=excluded.pk).exists()
    assert report_feedback_reviews().filter(pk=excluded.pk).exists()
    response = api_client.post(f"{BASE}start-raw/", {}, format="json")
    assert response.status_code == 202
    assert response.data["queued"] == 1
    assert StructuredPoolItem.objects.filter(batch_id__in=response.data["batch_ids"], content=new).exists()
    assert len(queued) == 2
