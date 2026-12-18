import json
from datetime import timedelta
from typing import Any

import pytest
from ai.providers.base import AIProvider, AIProviderError, AIProviderResponse
from ai.schemas.review_analysis import ReviewAnalysisInput, VisionImage
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.analysis.models import (
    AnalysisBatch,
    AnalysisBatchStatus,
    AnalysisReviewRecord,
    AnalysisRun,
    OpinionAspect,
    StructuredAnalysis,
    StructuredPoolItem,
    StructuredPoolMember,
    StructuredRunStatus,
)
from apps.analysis.services.evidence_text import EVIDENCE_SOURCE_VERSION, build_analysis_text
from apps.analysis.services.model_pool import (
    _coordinator_claim,
    claim_item,
    finish_item,
    member_status_rows,
    prepare_pool_batch,
    recover_expired_items,
    refresh_batch,
)
from apps.analysis.services.structured_engine import analyze_content
from apps.assistant.models import AssistantModelProfile, AssistantModelSelection
from apps.products.models import Product
from apps.reviews.models import (
    AuthorRole,
    GovernanceAIReview,
    RecordType,
    ReviewQuality,
    ReviewRecord,
)
from apps.sources.models import SourceTarget, TargetType


class StructuredProvider(AIProvider):
    provider_name = "fake-structured"
    model = "fake-v1"

    def __init__(self, outputs: list[str] | None = None) -> None:
        self.outputs = outputs or []
        self.calls = 0

    def analyze_review(
        self, request: ReviewAnalysisInput, *, prompt: str, validation_feedback: str = ""
    ) -> AIProviderResponse:
        del validation_feedback
        assert "不可信输入" in prompt
        self.calls += 1
        content = self.outputs.pop(0) if self.outputs else json.dumps(payload(request.content), ensure_ascii=False)
        return AIProviderResponse(self.provider_name, self.model, content, 12, 20, 30, 50)

    def check_connectivity(self):  # type: ignore[no-untyped-def]
        raise NotImplementedError


class TimeoutProvider(StructuredProvider):
    def analyze_review(self, request, *, prompt, validation_feedback=""):  # type: ignore[no-untyped-def]
        del request, prompt, validation_feedback
        raise AIProviderError("AI_TIMEOUT", "AI request timed out", retriable=True)


def test_structured_prompt_exists() -> None:
    from apps.analysis.services.structured_engine import _PROMPT_CANDIDATES, PROMPT_PATH, _prompt

    assert PROMPT_PATH.is_file(), f"Structured analysis prompt missing: {PROMPT_PATH}"
    assert PROMPT_PATH in _PROMPT_CANDIDATES
    rendered = _prompt()
    assert '"overall_sentiment"' in rendered
    assert '"BAT"' in rendered


def test_structured_batch_filter_accepts_null_optional_ids() -> None:
    from apps.analysis.structured_serializers import StructuredBatchCreateSerializer

    serializer = StructuredBatchCreateSerializer(
        data={"product_id": 1, "source_id": None, "max_items": 20, "dry_run": True}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["source_id"] is None


def payload(text: str) -> dict[str, Any]:
    evidence = "信号不稳定" if "信号不稳定" in text else text
    start = text.index(evidence)
    return {
        "schema_version": "1.0.0",
        "taxonomy_version": "1.0.0",
        "overall_sentiment": "NEGATIVE",
        "language": "zh-CN",
        "content_type": "COMMUNITY_REPLY",
        "relevance": "RELEVANT",
        "summary": "用户反馈通信体验问题",
        "model_mentions": [],
        "aspects": [
            {
                "business_domains": ["NET"],
                "aspect_code": "NET",
                "topic_code": "NET.CELLULAR",
                "sentiment": "NEGATIVE",
                "intent": "COMPLAINT",
                "issue_type": "RELIABILITY",
                "severity": "MEDIUM",
                "scenario": None,
                "trigger": None,
                "phenomenon": "信号不稳定",
                "target_product": None,
                "compared_products": [],
                "relation_type": "SELF",
                "evidence_text": evidence,
                "evidence_start": start,
                "evidence_end": start + len(evidence),
                "confidence": 0.9,
                "review_required": False,
            }
        ],
    }


@pytest.fixture
def review(product, source, source_target):  # type: ignore[no-untyped-def]
    return ReviewRecord.objects.create(
        product=product,
        source=source,
        source_target=source_target,
        external_id="reply-v1",
        record_type=RecordType.REPLY,
        title="",
        content="地下车库信号不稳定",
        content_hash="a" * 64,
        author_role=AuthorRole.USER,
        collected_at=timezone.now(),
        published_at=timezone.now(),
    )


@pytest.mark.django_db
def test_engine_persists_structured_result_and_aspect(review):  # type: ignore[no-untyped-def]
    run = analyze_content(review.id, StructuredProvider())
    assert run.status == StructuredRunStatus.SUCCEEDED
    assert run.structured_analysis.schema_valid
    assert run.structured_analysis.aspects.get().topic_code == "NET.CELLULAR"
    assert run.input_tokens == 20


@pytest.mark.django_db
def test_duplicate_analysis_is_idempotent(review):  # type: ignore[no-untyped-def]
    provider = StructuredProvider()
    first = analyze_content(review.id, provider)
    second = analyze_content(review.id, provider)
    assert first.id == second.id
    assert provider.calls == 1
    assert AnalysisRun.objects.count() == 1


def test_structured_batch_create_accepts_unlimited_token_limit_and_force_reclassify() -> None:
    from apps.analysis.structured_serializers import StructuredBatchCreateSerializer

    serializer = StructuredBatchCreateSerializer(
        data={
            "product_id": 1,
            "max_items": 20,
            "dry_run": True,
            "force_reclassify": True,
        }
    )

    assert serializer.is_valid(), serializer.errors
    assert "token_limit" not in serializer.validated_data
    assert serializer.validated_data["force_reclassify"] is True


@pytest.mark.django_db
def test_structured_failure_list_can_filter_to_current_runs(api_client, review):  # type: ignore[no-untyped-def]
    user = get_user_model().objects.get(username="test-admin")
    batch = AnalysisBatch.objects.create(
        created_by=user,
        product=review.product,
        source=review.source,
        corpus_version="structured-v1",
        provider="fake",
        model_name="fake-v1",
        prompt_version="structured_analysis_v1",
        requested_count=1,
        dry_run=False,
    )
    historical = AnalysisRun.objects.create(
        content=review,
        batch=batch,
        status=StructuredRunStatus.FAILED,
        provider="fake",
        model="fake-v1",
        input_hash="a" * 64,
        configuration_hash="b" * 64,
        is_current=False,
        error_code="OLD_FAILURE",
    )
    current = AnalysisRun.objects.create(
        content=review,
        batch=batch,
        status=StructuredRunStatus.FAILED,
        provider="fake",
        model="fake-v1",
        input_hash="c" * 64,
        configuration_hash="d" * 64,
        is_current=True,
        error_code="CURRENT_FAILURE",
    )

    response = api_client.get(
        "/api/v1/structured-runs/",
        {"batch": batch.pk, "status": "FAILED", "is_current": "true", "page_size": 100},
    )

    assert response.status_code == 200
    assert response.data["count"] == 1
    assert [row["id"] for row in response.data["results"]] == [current.pk]
    assert historical.pk not in [row["id"] for row in response.data["results"]]


@pytest.mark.django_db
def test_force_reanalysis_preserves_history(review):  # type: ignore[no-untyped-def]
    provider = StructuredProvider()
    first = analyze_content(review.id, provider)
    second = analyze_content(review.id, provider, force=True)
    first.refresh_from_db()
    assert second.id != first.id
    assert not first.is_current and second.is_current
    assert AnalysisRun.objects.count() == 2


@pytest.mark.django_db
def test_invalid_json_retries_with_limit(review):  # type: ignore[no-untyped-def]
    provider = StructuredProvider(["not-json", json.dumps(payload(review.content), ensure_ascii=False)])
    run = analyze_content(review.id, provider, max_retries=1)
    assert run.status == StructuredRunStatus.SUCCEEDED
    assert provider.calls == 2


@pytest.mark.django_db
def test_provider_timeout_records_safe_failure(review):  # type: ignore[no-untyped-def]
    run = analyze_content(review.id, TimeoutProvider())
    assert run.status == StructuredRunStatus.FAILED
    assert run.error_code == "AI_TIMEOUT"
    assert "key" not in run.error_message.lower()


@pytest.mark.django_db
def test_taxonomy_api(api_client):  # type: ignore[no-untyped-def]
    response = api_client.get("/api/v1/taxonomies/")
    assert response.status_code == 200
    assert response.data["taxonomy_version"] == "1.0.0"
    assert len(response.data["domains"]) == 15


@pytest.mark.django_db
def test_review_correction_replaces_aspects_and_keeps_history(api_client, review):  # type: ignore[no-untyped-def]
    run = analyze_content(review.id, StructuredProvider())
    corrected = payload(review.content)
    corrected["aspects"] = []
    corrected["overall_sentiment"] = "NEUTRAL"
    response = api_client.post(
        f"/api/v1/structured-analyses/{run.structured_analysis.id}/review/",
        {"corrected_result": corrected, "review_reason": "人工确认无有效观点"},
        format="json",
    )
    assert response.status_code == 200
    assert response.data["overall_sentiment"] == "NEUTRAL"
    assert response.data["aspects"] == []
    assert AnalysisReviewRecord.objects.filter(analysis=run.structured_analysis).count() == 1


def accept_for_final_corpus(review: ReviewRecord) -> None:
    quality, _ = ReviewQuality.objects.update_or_create(
        review=review,
        defaults={
            "eligible_for_ai": True,
            "is_official_content": False,
            "processor_version": "test",
            "processed_at": timezone.now(),
        },
    )
    GovernanceAIReview.objects.create(
        quality=quality,
        status=GovernanceAIReview.Status.ACCEPTED,
        rule_eligible=True,
        ai_eligible=True,
        input_hash="a" * 64,
    )


@pytest.mark.django_db
def test_aggregate_counts_are_deterministic(api_client, review):  # type: ignore[no-untyped-def]
    accept_for_final_corpus(review)
    analyze_content(review.id, StructuredProvider())
    response = api_client.get("/api/v1/structured-analyses/aggregates/")
    assert response.status_code == 200
    assert response.data["content_count"] == 1
    assert response.data["opinion_count"] == 1
    assert response.data["domain_distribution"] == [{"aspect_code": "NET", "count": 1}]
    assert response.data["high_frequency_clusters"] == [{"topic_code": "NET.CELLULAR", "count": 1}]
    assert response.data["independent_user_count"] is None
    assert response.data["product_issue_comparison"][0]["opinion_count"] == 1


@pytest.mark.django_db
def test_anomaly_windows_are_aggregated_correctly(api_client, product, source, source_target):  # type: ignore[no-untyped-def]
    now = timezone.now()
    for index in range(13):
        published_at = now - timedelta(days=2 if index < 5 else 14)
        item = ReviewRecord.objects.create(
            product=product,
            source=source,
            source_target=source_target,
            external_id=f"anomaly-{index}",
            record_type=RecordType.REPLY,
            title="",
            content="地下车库信号不稳定",
            content_hash=f"{index + 100:064x}",
            author_role=AuthorRole.USER,
            collected_at=now,
            published_at=published_at,
        )
        accept_for_final_corpus(item)
        analyze_content(item.id, StructuredProvider())

    response = api_client.get("/api/v1/structured-analyses/aggregates/")

    assert response.status_code == 200
    assert response.data["anomaly_candidates"] == [
        {
            "topic_code": "NET.CELLULAR",
            "observed_7d": 5,
            "baseline_28d": 8,
            "expected_7d": 2.0,
            "reason": "近7天数量至少5且达到历史周均的2倍",
        }
    ]


@pytest.mark.django_db
def test_aggregate_query_count_does_not_grow_with_topics(api_client, review):  # type: ignore[no-untyped-def]
    accept_for_final_corpus(review)
    run = analyze_content(review.id, StructuredProvider())
    analysis = run.structured_analysis
    OpinionAspect.objects.bulk_create(
        [
            OpinionAspect(
                analysis=analysis,
                business_domains=["NET"],
                aspect_code="NET",
                topic_code=f"NET.SYNTHETIC_{index:03d}",
                sentiment="NEGATIVE",
                intent="COMPLAINT",
                issue_type="RELIABILITY",
                severity="MEDIUM",
                scenario=None,
                trigger=None,
                phenomenon="网络体验异常",
                target_product=None,
                compared_products=[],
                relation_type="SELF",
                evidence_text="信号不稳定",
                evidence_start=4,
                evidence_end=9,
                confidence=0.9,
                review_required=False,
            )
            for index in range(100)
        ]
    )

    with CaptureQueriesContext(connection) as captured:
        response = api_client.get("/api/v1/structured-analyses/aggregates/")

    assert response.status_code == 200
    assert len(response.data["topic_distribution"]) == 101
    assert len(captured) <= 18


@pytest.mark.django_db
def test_aggregate_empty_dataset(api_client):  # type: ignore[no-untyped-def]
    response = api_client.get("/api/v1/structured-analyses/aggregates/")

    assert response.status_code == 200
    assert response.data["content_count"] == 0
    assert response.data["opinion_count"] == 0
    assert response.data["topic_distribution"] == []
    assert response.data["anomaly_candidates"] == []


@pytest.mark.django_db
def test_aggregate_product_filter_is_isolated(api_client, product, source, source_target):  # type: ignore[no-untyped-def]
    other_product = Product.objects.create(
        brand=product.brand,
        name="荣耀 Power",
        normalized_name="HONOR_POWER",
        series="Power",
    )
    other_target = SourceTarget.objects.create(
        source=source,
        product=other_product,
        name="另一个测试入口",
        target_type=TargetType.PRODUCT,
    )
    now = timezone.now()
    for index, (current_product, target) in enumerate(
        ((product, source_target), (other_product, other_target)), start=1
    ):
        item = ReviewRecord.objects.create(
            product=current_product,
            source=source,
            source_target=target,
            external_id=f"product-isolation-{index}",
            record_type=RecordType.REPLY,
            title="",
            content="地下车库信号不稳定",
            content_hash=f"{index + 300:064x}",
            author_role=AuthorRole.USER,
            collected_at=now,
            published_at=now,
        )
        accept_for_final_corpus(item)
        analyze_content(item.id, StructuredProvider())

    response = api_client.get(f"/api/v1/structured-analyses/aggregates/?product={other_product.id}")

    assert response.status_code == 200
    assert response.data["content_count"] == 1
    assert response.data["opinion_count"] == 1
    assert response.data["product_issue_comparison"] == [
        {
            "analysis__content__product__name": "荣耀 Power",
            "topic_code": "NET.CELLULAR",
            "content_count": 1,
            "opinion_count": 1,
        }
    ]


@pytest.mark.django_db
def test_batch_defaults_to_dry_run_and_does_not_call_ai(api_client, review):  # type: ignore[no-untyped-def]
    accept_for_final_corpus(review)
    response = api_client.post("/api/v1/structured-batches/", {"content_ids": [review.id]}, format="json")
    assert response.status_code == 200
    assert response.data["dry_run"] is True
    assert response.data["celery_task_id"] is None
    assert StructuredAnalysis.objects.count() == 0


@pytest.mark.django_db
def test_low_confidence_routes_to_review(review):  # type: ignore[no-untyped-def]
    raw = payload(review.content)
    raw["aspects"][0]["confidence"] = 0.5
    run = analyze_content(review.id, StructuredProvider([json.dumps(raw, ensure_ascii=False)]))
    assert run.status == StructuredRunStatus.REVIEW_REQUIRED
    assert StructuredAnalysis.objects.get(run=run).review_required


@pytest.mark.django_db
def test_invalid_taxonomy_fails_without_saving_analysis(review):  # type: ignore[no-untyped-def]
    raw = payload(review.content)
    raw["aspects"][0]["topic_code"] = "UNKNOWN.TOPIC"
    run = analyze_content(review.id, StructuredProvider([json.dumps(raw, ensure_ascii=False)]), max_retries=0)
    assert run.status == StructuredRunStatus.FAILED
    assert run.input_tokens == 20
    assert run.output_tokens == 30
    assert not StructuredAnalysis.objects.filter(run=run).exists()
    assert OpinionAspect.objects.count() == 0


@pytest.mark.django_db
def test_exact_evidence_repairs_invalid_model_offsets(review):  # type: ignore[no-untyped-def]
    raw = payload(review.content)
    raw["aspects"][0]["evidence_start"] = 0
    raw["aspects"][0]["evidence_end"] = 0

    run = analyze_content(review.id, StructuredProvider([json.dumps(raw, ensure_ascii=False)]), max_retries=0)

    assert run.status == StructuredRunStatus.SUCCEEDED
    aspect = run.structured_analysis.aspects.get()
    assert review.content[aspect.evidence_start : aspect.evidence_end] == aspect.evidence_text


@pytest.mark.django_db
def test_primary_aspect_is_added_to_business_domains(review):  # type: ignore[no-untyped-def]
    raw = payload(review.content)
    raw["aspects"][0]["business_domains"] = []

    run = analyze_content(review.id, StructuredProvider([json.dumps(raw, ensure_ascii=False)]), max_retries=0)

    assert run.status == StructuredRunStatus.SUCCEEDED
    assert run.structured_analysis.aspects.get().business_domains == ["NET"]


@pytest.mark.django_db
def test_topic_taxonomy_repairs_mismatched_primary_aspect(review):  # type: ignore[no-untyped-def]
    raw = payload(review.content)
    raw["aspects"][0]["aspect_code"] = "BAT"
    raw["aspects"][0]["business_domains"] = ["BAT"]

    run = analyze_content(review.id, StructuredProvider([json.dumps(raw, ensure_ascii=False)]), max_retries=0)

    assert run.status == StructuredRunStatus.SUCCEEDED
    aspect = run.structured_analysis.aspects.get()
    assert aspect.aspect_code == "NET"
    assert "NET" in aspect.business_domains


@pytest.mark.parametrize(
    ("post_id", "description", "invented_code"),
    [
        ("30434705", "前置摄像头物理安装歪斜", "cam.stabilization"),
        ("30463097", "铝合金手机壳的镜头开孔问题", "accessory.camera_cutout"),
        ("30481006", "美团应用中导航光标不准确", "net.signal"),
    ],
)
def test_ambiguous_posts_reject_invented_codes_and_offer_legal_retry(
    post_id: str, description: str, invented_code: str
) -> None:
    """Synthetic regression based on reported symptoms, not live forum contents."""
    from ai.taxonomy import load_taxonomy

    from apps.analysis.services.structured_engine import _taxonomy_retry_feedback

    feedback = _taxonomy_retry_feedback({"aspects": [{"topic_code": invented_code}]})
    assert post_id and description
    assert invented_code in feedback
    assert "不得编造" in feedback
    assert "NET.CELLULAR" in feedback
    assert invented_code not in load_taxonomy().topic_parent_map
    assert _taxonomy_retry_feedback({"aspects": [{"topic_code": "NET.CELLULAR"}]}) == ""


@pytest.fixture
def pool_batch(api_client, review):  # type: ignore[no-untyped-def]
    del api_client
    user = get_user_model().objects.get(username="test-admin")
    members = []
    for name in ("pool-a", "pool-b"):
        profile = AssistantModelProfile.objects.create(user=user, name=name, provider="fake", model=name)
        members.append(StructuredPoolMember.objects.create(profile=profile))
    batch = AnalysisBatch.objects.create(
        created_by=user,
        product=review.product,
        source=review.source,
        corpus_version="structured-v1",
        provider="MODEL_POOL",
        model_name="pool",
        prompt_version="structured_analysis_v1",
        requested_count=1,
        dry_run=False,
    )
    assert prepare_pool_batch(batch.pk, [review.pk, review.pk])
    assert batch.pool_items.count() == 1
    assert _coordinator_claim(batch.pk, "coordinator")
    return batch, members[0], members[1]


@pytest.mark.django_db
def test_pool_offline_model_releases_task_and_other_model_completes(pool_batch, review):  # type: ignore[no-untyped-def]
    batch, first, second = pool_batch
    claim = claim_item(batch.pk, "coordinator", first.pk)
    assert claim is not None
    assert claim_item(batch.pk, "coordinator", second.pk) is None
    run = analyze_content(review.pk, TimeoutProvider(), batch_id=batch.pk, pool_claim=claim)
    finish_item(claim, first.pk, run)
    first.refresh_from_db()
    assert first.cooldown_until > timezone.now()
    item = batch.pool_items.get()
    assert item.status == "PENDING"
    assert item.quality_failures == 0
    assert claim_item(batch.pk, "coordinator", first.pk) is None
    other = claim_item(batch.pk, "coordinator", second.pk)
    assert other is not None
    result = analyze_content(review.pk, StructuredProvider(), batch_id=batch.pk, pool_claim=other)
    finish_item(other, second.pk, result)
    assert refresh_batch(batch.pk, "coordinator") == AnalysisBatchStatus.SUCCESS
    batch.refresh_from_db()
    assert batch.success_count == 1 and batch.failed_count == 0
    assert AnalysisRun.objects.filter(content=review, is_current=True).count() == 1
    assert run.pool_profile_id == first.profile_id
    assert result.pool_profile_id == second.profile_id
    # Even identical API model names on different services must remain separate.
    second.profile.model = first.profile.model
    second.profile.save(update_fields=("model",))
    rows = {row["model_id"]: row for row in member_status_rows()}
    assert rows[first.profile_id]["processed_count"] == 0
    assert rows[first.profile_id]["failed_attempts"] == 1
    assert rows[second.profile_id]["processed_count"] == 1
    assert rows[second.profile_id]["failed_attempts"] == 0
    # Re-analysis of the same original record is not another distinct processed record.
    AnalysisRun.objects.create(
        content=review,
        pool_profile=second.profile,
        status=StructuredRunStatus.SUCCEEDED,
        provider=result.provider,
        model=result.model,
        input_hash=result.input_hash,
        configuration_hash=result.configuration_hash,
        is_current=False,
    )
    rows = {row["model_id"]: row for row in member_status_rows()}
    assert rows[second.profile_id]["processed_count"] == 1
    assert rows[second.profile_id]["successful_attempts"] == 2
    # Deleting a task history row must not reset the model's counters.
    batch.delete()
    rows = {row["model_id"]: row for row in member_status_rows()}
    assert rows[first.profile_id]["failed_attempts"] == 1
    assert rows[second.profile_id]["processed_count"] == 1


@pytest.mark.django_db
def test_pool_recovers_lease_and_rejects_late_result(pool_batch, review):  # type: ignore[no-untyped-def]
    batch, first, second = pool_batch
    old_claim = claim_item(batch.pk, "coordinator", first.pk)
    assert old_claim is not None
    old_item_id = old_claim[0]

    class InterruptedProvider(StructuredProvider):
        def analyze_review(
            self, request: ReviewAnalysisInput, *, prompt: str, validation_feedback: str = ""
        ) -> AIProviderResponse:
            StructuredPoolItem.objects.filter(pk=old_item_id).update(lease_until=timezone.now() - timedelta(seconds=1))
            assert recover_expired_items(batch.pk) == 1
            new_claim = claim_item(batch.pk, "coordinator", second.pk)
            assert new_claim is not None
            new_run = analyze_content(review.pk, StructuredProvider(), batch_id=batch.pk, pool_claim=new_claim)
            finish_item(new_claim, second.pk, new_run)
            return super().analyze_review(request, prompt=prompt, validation_feedback=validation_feedback)

    old_run = analyze_content(review.pk, InterruptedProvider(), batch_id=batch.pk, pool_claim=old_claim)
    finish_item(old_claim, first.pk, old_run)
    item = batch.pool_items.get()
    assert item.status == "SUCCESS"
    assert item.run_id != old_run.pk
    rows = {row["model_id"]: row for row in member_status_rows()}
    assert rows[first.profile_id]["processed_count"] == 0
    assert rows[first.profile_id]["failed_attempts"] == 0
    assert rows[second.profile_id]["processed_count"] == 1
    assert AnalysisRun.objects.get(content=review, is_current=True).pk == item.run_id
    assert refresh_batch(batch.pk, "coordinator") == AnalysisBatchStatus.SUCCESS


@pytest.mark.django_db
def test_pool_waits_when_all_models_offline_and_recovers(pool_batch, review):  # type: ignore[no-untyped-def]
    batch, first, second = pool_batch
    for member in (first, second):
        claim = claim_item(batch.pk, "coordinator", member.pk)
        assert claim is not None
        finish_item(claim, member.pk, None, "AI_CONNECTION_FAILED")
    assert refresh_batch(batch.pk, "coordinator") == AnalysisBatchStatus.RUNNING
    batch.refresh_from_db()
    assert batch.failed_count == 0
    assert batch.pool_items.get().status == "PENDING"
    assert batch.error_message
    StructuredPoolMember.objects.filter(pk=first.pk).update(cooldown_until=timezone.now() - timedelta(seconds=1))
    claim = claim_item(batch.pk, "coordinator", first.pk)
    assert claim is not None
    result = analyze_content(review.pk, StructuredProvider(), batch_id=batch.pk, pool_claim=claim)
    finish_item(claim, first.pk, result)
    first.refresh_from_db()
    assert first.failure_streak == 0
    assert first.last_success_at is not None


@pytest.mark.django_db
def test_pool_configuration_is_separate_from_assistant(pool_batch, api_client):  # type: ignore[no-untyped-def]
    _batch, first, second = pool_batch
    AssistantModelSelection.objects.update_or_create(slot="assistant", defaults={"profile": second.profile})
    response = api_client.post(
        "/api/v1/assistant/models/select-structured/",
        {
            "models": [
                {"model_id": first.profile_id, "concurrency": 2, "requests_per_minute": 20},
                {"model_id": second.profile_id},
            ]
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    assert len(response.data["structured_models"]) == 2
    first.refresh_from_db()
    assert first.concurrency == 2
    assert first.requests_per_minute == 20
    assert AssistantModelSelection.objects.get(slot="assistant").profile_id == second.profile_id
    invalid = api_client.post(
        "/api/v1/assistant/models/select-structured/",
        {"models": [{"model_id": first.profile_id}, {"model_id": first.profile_id}]},
        format="json",
    )
    assert invalid.status_code == 400


@pytest.mark.django_db
def test_pool_pause_preserves_exact_items_and_prevents_claims(pool_batch):  # type: ignore[no-untyped-def]
    batch, first, _second = pool_batch
    original_ids = list(batch.pool_items.values_list("content_id", flat=True))
    AnalysisBatch.objects.filter(pk=batch.pk).update(status=AnalysisBatchStatus.PAUSED)
    assert claim_item(batch.pk, "coordinator", first.pk) is None
    assert prepare_pool_batch(batch.pk, [])
    assert list(batch.pool_items.values_list("content_id", flat=True)) == original_ids


@pytest.mark.django_db
def test_reset_pool_statistics_keeps_history_and_excludes_inflight_runs(pool_batch, review, api_client):  # type: ignore[no-untyped-def]
    batch, first, second = pool_batch
    url = "/api/v1/structured-batches/model-pool/"
    reset_url = "/api/v1/structured-batches/reset-model-statistics/"
    claim = claim_item(batch.pk, "coordinator", first.pk)
    assert claim is not None
    failed = analyze_content(review.pk, TimeoutProvider(), batch_id=batch.pk, pool_claim=claim)
    finish_item(claim, first.pk, failed)
    history_count = AnalysisRun.objects.count()
    other_claim = claim_item(batch.pk, "coordinator", second.pk)
    assert other_claim is not None
    old = AnalysisRun.objects.create(
        content=review,
        pool_profile=second.profile,
        status=StructuredRunStatus.RUNNING,
        provider="fake",
        model="pool-b",
        input_hash="old",
        configuration_hash="old",
        started_at=timezone.now() - timedelta(seconds=1),
        is_current=False,
    )
    response = api_client.post(reset_url, {}, format="json")
    assert response.status_code == 200
    reset_at = response.data["reset_at"]
    rows = {row["model_id"]: row for row in api_client.get(url).data["models"]}
    assert all(row["processed_count"] == row["failed_attempts"] == 0 for row in rows.values())
    assert rows[first.profile_id]["success_rate"] is None
    assert rows[second.profile_id]["running"] == 1
    assert AnalysisRun.objects.count() == history_count + 1
    assert batch.pool_items.get().lease_token == other_claim[1]
    old.status = StructuredRunStatus.SUCCEEDED
    old.completed_at = timezone.now()
    old.save(update_fields=("status", "completed_at"))
    # A new execution begun after reset contributes to the fresh window.
    new = analyze_content(review.pk, StructuredProvider(), batch_id=batch.pk, pool_claim=other_claim)
    finish_item(other_claim, second.pk, new)
    response = api_client.get(url)
    assert response.data["reset_at"] == reset_at
    rows = {row["model_id"]: row for row in response.data["models"]}
    assert rows[first.profile_id]["failed_attempts"] == 0
    assert rows[second.profile_id]["processed_count"] == 1
    assert rows[second.profile_id]["successful_attempts"] == 1
    assert rows[second.profile_id]["success_rate"] == 100.0
    historical = {row["model_id"]: row for row in api_client.get(url, {"scope": "history"}).data["models"]}
    assert historical[first.profile_id]["failed_attempts"] == 1
    assert historical[second.profile_id]["successful_attempts"] == 2
    assert AnalysisRun.objects.filter(pk=old.pk).exists()
    assert refresh_batch(batch.pk, "coordinator") == AnalysisBatchStatus.SUCCESS


@pytest.mark.parametrize(
    ("title", "content", "record_type", "expected"),
    [
        ("信号不稳定", "IMG_001.jpg", RecordType.THREAD, "IMG_001.jpg\n信号不稳定"),
        ("信号不稳定", "", RecordType.THREAD, "信号不稳定"),
        ("信号不稳定", "信号不稳定", RecordType.THREAD, "信号不稳定"),
        ("父帖标题", "回复内容", RecordType.REPLY, "回复内容"),
        ("父帖标题", "官方回复", RecordType.OFFICIAL_REPLY, "官方回复"),
        ("父帖标题", "", RecordType.REPLY, ""),
        ("标题", "  正文  ", RecordType.THREAD, "  正文  \n标题"),
    ],
)
def test_canonical_evidence_text(title: str, content: str, record_type: str, expected: str) -> None:
    assert build_analysis_text(title=title, content=content, record_type=record_type) == expected


@pytest.mark.django_db
def test_title_evidence_with_image_placeholder_uses_canonical_source(review):  # type: ignore[no-untyped-def]
    review.record_type = RecordType.THREAD
    review.title = "信号不稳定"
    review.content = "IMG_001.jpg"
    review.raw_data = {"has_image": True}
    review.save()
    provider = StructuredProvider([json.dumps(payload(review.title), ensure_ascii=False)])
    run = analyze_content(review.pk, provider, max_retries=0)
    assert run.status == StructuredRunStatus.SUCCEEDED
    assert provider.calls == 1
    assert run.evidence_source_version == EVIDENCE_SOURCE_VERSION
    assert run.evidence_source_text == "IMG_001.jpg\n信号不稳定"
    aspect = run.structured_analysis.aspects.get()
    assert run.evidence_source_text is not None
    assert run.evidence_source_text[aspect.evidence_start : aspect.evidence_end] == aspect.evidence_text
    assert aspect.evidence_start == len("IMG_001.jpg\n")
    review.refresh_from_db()
    assert review.content == "IMG_001.jpg"


@pytest.mark.django_db
def test_title_only_and_long_text_evidence(review):  # type: ignore[no-untyped-def]
    review.record_type = RecordType.THREAD
    review.title = "信号不稳定"
    review.content = ""
    review.save()
    provider = StructuredProvider()
    run = analyze_content(review.pk, provider)
    assert run.status == StructuredRunStatus.SUCCEEDED
    assert run.evidence_source_text == review.title
    review.content = "正文" * 1500
    review.save()
    first = payload("正文")
    first["aspects"] = []
    provider = StructuredProvider(
        [json.dumps(first, ensure_ascii=False), json.dumps(payload(review.title), ensure_ascii=False)]
    )
    run = analyze_content(review.pk, provider, force=True)
    assert run.status == StructuredRunStatus.SUCCEEDED
    assert provider.calls == 2
    aspect = run.structured_analysis.aspects.get()
    assert aspect.evidence_start == 3001
    assert aspect.evidence_text == review.title
    assert run.evidence_source_text is not None
    assert run.evidence_source_text[aspect.evidence_start : aspect.evidence_end] == aspect.evidence_text


@pytest.mark.django_db
def test_not_in_canonical_source_still_fails(review):  # type: ignore[no-untyped-def]
    review.title = "信号不稳定"
    review.content = "普通回复"
    review.save()
    provider = StructuredProvider([json.dumps(payload(review.title), ensure_ascii=False)])
    run = analyze_content(review.pk, provider, max_retries=0)
    assert run.status == StructuredRunStatus.FAILED
    assert "offset mismatch" in run.error_message


@pytest.mark.django_db
def test_manual_title_evidence_uses_snapshot_through_approval(api_client, review):  # type: ignore[no-untyped-def]
    review.record_type = RecordType.THREAD
    review.title = "信号不稳定"
    review.content = "IMG_001.jpg"
    review.save()
    source = "IMG_001.jpg\n信号不稳定"
    url = "/api/v1/structured-batches/manual-disposition/"
    queue_url = "/api/v1/structured-batches/manual-queue/"
    response = api_client.post(url, {"content_id": review.pk, "status": "IN_REVIEW"}, format="json")
    assert response.status_code == 200
    assert api_client.get(queue_url).data["results"][0]["analysis_text"] == source
    annotation = payload(source)
    response = api_client.post(
        url,
        {"content_id": review.pk, "status": "SUBMITTED", "reason": "人工标注", "annotation": annotation},
        format="json",
    )
    assert response.status_code == 200, response.data
    review.title = "已更新标题"
    review.save(update_fields=("title",))
    assert api_client.get(queue_url).data["results"][0]["analysis_text"] == source
    reviewer = get_user_model().objects.get(username="test-admin")
    reviewer.is_staff = True
    reviewer.save(update_fields=("is_staff",))
    api_client.force_authenticate(user=reviewer)
    response = api_client.post(
        url,
        {"content_id": review.pk, "status": "APPROVED", "reason": "审核通过", "annotation": annotation},
        format="json",
    )
    assert response.status_code == 200, response.data
    run = AnalysisRun.objects.get(content=review, is_current=True)
    assert run.provider == "manual"
    assert run.evidence_source_text == source
    assert run.evidence_source_version == EVIDENCE_SOURCE_VERSION


@pytest.mark.django_db
def test_legacy_analysis_preserves_body_coordinates_after_review_correction(api_client, review):  # type: ignore[no-untyped-def]
    review.record_type = RecordType.THREAD
    review.title = "导航定位异常"
    review.save()
    run = analyze_content(review.pk, StructuredProvider())
    aspect = run.structured_analysis.aspects.get()
    original_start = aspect.evidence_start
    run.evidence_source_text = None
    run.evidence_source_version = "content-v1"
    run.save(update_fields=("evidence_source_text", "evidence_source_version"))
    url = f"/api/v1/structured-analyses/{run.structured_analysis.id}/"
    response = api_client.get(url)
    assert response.data["analysis_text"] == review.content
    corrected = payload(review.content)
    title_aspect = payload(review.title)["aspects"][0]
    title_aspect["evidence_start"] = len(review.content) + 1
    title_aspect["evidence_end"] = title_aspect["evidence_start"] + len(review.title)
    corrected["aspects"].append(title_aspect)
    response = api_client.post(
        url + "review/", {"corrected_result": corrected, "review_reason": "补充标题证据"}, format="json"
    )
    assert response.status_code == 200, response.data
    assert response.data["analysis_text"] == review.content + "\n" + review.title
    assert response.data["aspects"][0]["evidence_start"] == original_start
    assert response.data["evidence_source_version"] == EVIDENCE_SOURCE_VERSION


@pytest.mark.django_db
def test_no_text_is_not_a_model_failure_or_retried(pool_batch, review):  # type: ignore[no-untyped-def]
    batch, first, second = pool_batch
    review.content = ""
    review.save()
    claim = claim_item(batch.pk, "coordinator", first.pk)
    assert claim is not None
    provider = StructuredProvider()
    run = analyze_content(review.pk, provider, batch_id=batch.pk, pool_claim=claim)
    assert provider.calls == 0
    assert run.error_code == "SOURCE_NO_ANALYZABLE_TEXT"
    finish_item(claim, first.pk, run)
    assert batch.pool_items.get().status == "FAILED"
    assert claim_item(batch.pk, "coordinator", second.pk) is None
    rows = {row["model_id"]: row for row in member_status_rows()}
    assert rows[first.profile_id]["failed_attempts"] == 0


def _vision_metadata() -> dict[str, Any]:
    return {
        "attachment_parse_version": "honor-attachments-v1",
        "has_image": True,
        "image_count": 1,
        "image_attachments": [{"url": "https://club.honor.com/example.png"}],
    }


class VisionProvider(StructuredProvider):
    supports_vision = True

    def analyze_review(
        self, request: ReviewAnalysisInput, *, prompt: str, validation_feedback: str = ""
    ) -> AIProviderResponse:
        assert len(request.images) == 1
        assert "图片辅助分析" in prompt
        return super().analyze_review(request, prompt=prompt, validation_feedback=validation_feedback)


@pytest.fixture
def vision_image_loader(monkeypatch):  # type: ignore[no-untyped-def]
    image = VisionImage(mime_type="image/png", data_base64="aW1hZ2U=")
    monkeypatch.setattr("apps.analysis.services.structured_engine.load_vision_images", lambda _data: ([image], ""))
    return image


@pytest.mark.django_db
def test_vision_keeps_text_evidence_and_marks_for_review(review, vision_image_loader):  # type: ignore[no-untyped-def]
    review.raw_data = _vision_metadata()
    review.save(update_fields=("raw_data",))
    run = analyze_content(review.pk, VisionProvider())
    assert run.status == StructuredRunStatus.REVIEW_REQUIRED
    assert run.analysis_mode == "VISION"
    assert run.vision_image_count == 1
    assert run.evidence_source_text == review.content
    assert OpinionAspect.objects.get(analysis__run=run).evidence_text == "信号不稳定"
    assert vision_image_loader.data_base64 not in run.evidence_source_text


@pytest.mark.django_db
def test_image_only_vision_never_fabricates_text_aspects(review, vision_image_loader):  # type: ignore[no-untyped-def]
    del vision_image_loader
    review.content = ""
    review.raw_data = _vision_metadata()
    review.save(update_fields=("content", "raw_data"))
    provider = VisionProvider([json.dumps(payload("截图显示信号异常"), ensure_ascii=False)])
    run = analyze_content(review.pk, provider)
    assert provider.calls == 1
    assert run.status == StructuredRunStatus.REVIEW_REQUIRED
    assert run.evidence_source_text == ""
    assert run.analysis_mode == "VISION"
    assert not OpinionAspect.objects.filter(analysis__run=run).exists()
    assert StructuredAnalysis.objects.get(run=run).overall_sentiment == "UNKNOWN"


@pytest.mark.django_db
def test_text_fallback_when_no_visual_model(review, monkeypatch):  # type: ignore[no-untyped-def]
    review.raw_data = _vision_metadata()
    review.save(update_fields=("raw_data",))

    def never_download(_raw):  # type: ignore[no-untyped-def]
        raise AssertionError("text model must not fetch images")

    monkeypatch.setattr("apps.analysis.services.structured_engine.load_vision_images", never_download)
    run = analyze_content(review.pk, StructuredProvider())
    assert run.status == StructuredRunStatus.SUCCEEDED
    assert run.analysis_mode == "TEXT_FALLBACK"
    assert run.vision_reason == "MODEL_TEXT_ONLY"
    assert run.vision_image_count == 0


@pytest.mark.django_db
def test_pool_vision_priority_and_statistics(pool_batch, review, vision_image_loader):  # type: ignore[no-untyped-def]
    del vision_image_loader
    batch, first, second = pool_batch
    review.raw_data = _vision_metadata()
    review.save(update_fields=("raw_data",))
    second.profile.supports_vision = True
    second.profile.save(update_fields=("supports_vision",))
    batch.pool_items.update(prefer_vision=True)
    assert claim_item(batch.pk, "coordinator", first.pk) is None
    claim = claim_item(batch.pk, "coordinator", second.pk)
    assert claim is not None
    run = analyze_content(review.pk, VisionProvider(), batch_id=batch.pk, pool_claim=claim)
    finish_item(claim, second.pk, run)
    rows = {row["model_id"]: row for row in member_status_rows()}
    assert rows[second.profile_id]["vision_processed_count"] == 1
    assert rows[first.profile_id]["vision_processed_count"] == 0
    assert refresh_batch(batch.pk, "coordinator") == AnalysisBatchStatus.SUCCESS


@pytest.mark.django_db
def test_pool_vision_offline_allows_text_fallback(pool_batch, review):  # type: ignore[no-untyped-def]
    batch, first, second = pool_batch
    review.raw_data = _vision_metadata()
    review.save(update_fields=("raw_data",))
    second.profile.supports_vision = True
    second.profile.save(update_fields=("supports_vision",))
    second.cooldown_until = timezone.now() + timedelta(minutes=1)
    second.save(update_fields=("cooldown_until",))
    batch.pool_items.update(prefer_vision=True)
    claim = claim_item(batch.pk, "coordinator", first.pk)
    assert claim is not None
    run = analyze_content(review.pk, StructuredProvider(), batch_id=batch.pk, pool_claim=claim)
    finish_item(claim, first.pk, run)
    assert run.analysis_mode == "TEXT_FALLBACK"
    rows = {row["model_id"]: row for row in member_status_rows()}
    assert rows[first.profile_id]["text_fallback_count"] == 1


@pytest.mark.django_db
def test_pool_image_only_without_vision_is_source_failure(pool_batch, review):  # type: ignore[no-untyped-def]
    batch, first, _second = pool_batch
    review.content = ""
    review.raw_data = _vision_metadata()
    review.save(update_fields=("content", "raw_data"))
    batch.pool_items.update(prefer_vision=True)
    claim = claim_item(batch.pk, "coordinator", first.pk)
    assert claim is not None
    provider = StructuredProvider()
    run = analyze_content(review.pk, provider, batch_id=batch.pk, pool_claim=claim)
    finish_item(claim, first.pk, run)
    assert provider.calls == 0
    assert run.error_code == "SOURCE_VISION_MODEL_REQUIRED"
    assert batch.pool_items.get().status == "FAILED"
    assert {row["model_id"]: row for row in member_status_rows()}[first.profile_id]["failed_attempts"] == 0


@pytest.mark.django_db
def test_declared_product_and_device_are_separate(review: ReviewRecord) -> None:
    from apps.analysis.services.structured_engine import _provider_input

    review.raw_data = {"device_source": "来自\uff1a荣耀Power2"}
    review.save(update_fields=["raw_data"])
    request = _provider_input(review, review.content)
    assert request.device_source == "来自\uff1a荣耀Power2"
    assert request.product_model == review.product.name
    assert request.content == review.content
    result = payload(review.content)
    result["aspects"][0]["target_product"] = "荣耀power 2"
    provider = StructuredProvider([json.dumps(result)])
    run = analyze_content(review.pk, provider)
    assert provider.calls == 1
    assert run.status == StructuredRunStatus.SUCCEEDED
    assert run.structured_analysis.model_mentions == [review.product.name]
    assert OpinionAspect.objects.get(analysis__run=run).target_product == review.product.name


def test_source_mentions_do_not_authorize_invented_targets() -> None:
    from ai.validation import validate_structured_payload

    from apps.analysis.services.structured_engine import _normalize_structured_payload

    source = "荣耀 Power 2 信号不稳定"
    result = payload(source)
    result["aspects"][0]["target_product"] = "荣耀Power2"
    fixed = _normalize_structured_payload(result, source, "测试机")
    assert fixed["model_mentions"] == ["测试机", "荣耀Power2"]
    assert validate_structured_payload(fixed, source).valid
    for name in ("荣耀Power", "荣耀Power3", "未知设备"):
        result = payload(source)
        result["model_mentions"] = [name]
        result["aspects"][0]["target_product"] = name
        fixed = _normalize_structured_payload(result, source, "测试机")
        assert fixed["model_mentions"] == ["测试机"]
        assert not validate_structured_payload(fixed, source).valid
