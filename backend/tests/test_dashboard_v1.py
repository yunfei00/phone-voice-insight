# ruff: noqa: ARG001

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import UserProfile, UserRole
from apps.analysis.models import AnalysisRun, OpinionAspect, StructuredAnalysis, StructuredRunStatus
from apps.products.models import Product
from apps.reports.models import AggregateReport, ReportType
from apps.reports.services import generate_report
from apps.reviews.models import (
    AuthorRole,
    GovernanceAIReview,
    RecordType,
    ReviewQuality,
    ReviewRecord,
)
from apps.sources.models import DataSource, SourceTarget, TargetType


def create_issue(
    *,
    product: Product,
    source: DataSource,
    target: SourceTarget,
    external_id: str,
    published_at: datetime | None = None,
    governance_status: str = GovernanceAIReview.Status.ACCEPTED,
    official: bool = False,
    topic_code: str = "NET.CELLULAR",
    aspect_code: str = "NET",
    severity: str = "HIGH",
) -> ReviewRecord:
    published_at = published_at or timezone.now()
    content = f"{external_id} 地下车库信号不稳定"
    review = ReviewRecord.objects.create(
        product=product,
        source=source,
        source_target=target,
        external_id=external_id,
        record_type=RecordType.OFFICIAL_REPLY if official else RecordType.REPLY,
        title="用户反馈",
        content=content,
        content_hash=(external_id * 64)[:64],
        author_role=AuthorRole.OFFICIAL if official else AuthorRole.USER,
        is_official=official,
        source_url=f"https://example.com/{external_id}",
        collected_at=published_at,
        published_at=published_at,
    )
    quality = ReviewQuality.objects.create(
        review=review,
        normalized_text=content,
        has_meaningful_text=True,
        is_product_related=True,
        has_product_experience_signal=True,
        is_official_content=official,
        eligible_for_ai=not official,
        quality_score=0.9,
        processor_version="dashboard-test",
        processed_at=published_at,
    )
    GovernanceAIReview.objects.create(
        quality=quality,
        status=governance_status,
        rule_eligible=not official,
        ai_eligible=governance_status == GovernanceAIReview.Status.ACCEPTED,
        confidence=0.95,
        reason="测试",
        evidence="信号不稳定",
        provider="fake",
        model_name="fake-v1",
        input_hash=(f"hash-{external_id}" * 10)[:64],
        reviewed_at=published_at,
    )
    run = AnalysisRun.objects.create(
        content=review,
        status=StructuredRunStatus.SUCCEEDED,
        provider="fake",
        model="fake-v1",
        input_hash=(f"input-{external_id}" * 10)[:64],
        configuration_hash=(f"config-{external_id}" * 10)[:64],
        started_at=published_at,
        completed_at=published_at,
    )
    analysis = StructuredAnalysis.objects.create(
        run=run,
        content=review,
        overall_sentiment="NEGATIVE",
        language="zh-CN",
        content_type="COMMUNITY_REPLY",
        relevance="RELEVANT",
        summary="用户反馈信号问题",
        schema_valid=True,
        review_required=False,
    )
    evidence = "信号不稳定"
    start = content.index(evidence)
    OpinionAspect.objects.create(
        analysis=analysis,
        business_domains=[aspect_code],
        aspect_code=aspect_code,
        topic_code=topic_code,
        sentiment="NEGATIVE",
        intent="COMPLAINT",
        issue_type="RELIABILITY",
        severity=severity,
        phenomenon=evidence,
        relation_type="SELF",
        evidence_text=evidence,
        evidence_start=start,
        evidence_end=start + len(evidence),
        confidence=0.95,
    )
    return review


@pytest.fixture
def second_product(product):  # type: ignore[no-untyped-def]
    return Product.objects.create(
        brand=product.brand,
        name="荣耀 Power",
        normalized_name="HONOR_POWER",
        series="Power",
        is_active=True,
        show_in_dashboard=True,
    )


@pytest.fixture
def dashboard_data(product, second_product, source, source_target):  # type: ignore[no-untyped-def]
    second_target = SourceTarget.objects.create(
        source=source,
        product=second_product,
        name="第二入口",
        target_type=TargetType.COMMUNITY,
    )
    first = create_issue(product=product, source=source, target=source_target, external_id="a1")
    create_issue(
        product=product,
        source=source,
        target=source_target,
        external_id="uncertain",
        governance_status=GovernanceAIReview.Status.UNCERTAIN,
    )
    create_issue(product=product, source=source, target=source_target, external_id="official", official=True)
    create_issue(product=second_product, source=source, target=second_target, external_id="b1")
    return first


@pytest.mark.django_db
def test_overview_uses_real_accepted_distinct_feedback(api_client, dashboard_data):  # type: ignore[no-untyped-def]
    response = api_client.get("/api/v1/dashboard/overview/")
    assert response.status_code == 200
    assert response.data["raw_feedback"] == 4
    assert response.data["valid_feedback"] == 3
    assert response.data["ai_analyzed"] == 2
    assert response.data["explicit_issue_feedback"] == 2


@pytest.mark.django_db
def test_product_source_and_time_filters_are_isolated(api_client, dashboard_data, product):  # type: ignore[no-untyped-def]
    today = timezone.localdate().isoformat()
    response = api_client.get(
        "/api/v1/dashboard/overview/",
        {"product_id": product.id, "source_id": dashboard_data.source_id, "start_date": today, "end_date": today},
    )
    assert response.data["explicit_issue_feedback"] == 1
    assert response.data["raw_feedback"] == 3


@pytest.mark.django_db
def test_multiple_aspects_do_not_duplicate_total_feedback(api_client, dashboard_data):  # type: ignore[no-untyped-def]
    analysis = dashboard_data.structured_analyses.get()
    aspect = analysis.aspects.get()
    aspect.pk = None
    aspect.save()
    response = api_client.get("/api/v1/dashboard/overview/")
    assert response.data["explicit_issue_feedback"] == 2


@pytest.mark.django_db
def test_compared_product_negative_is_not_misattributed(api_client, product, source, source_target):  # type: ignore[no-untyped-def]
    review = create_issue(
        product=product,
        source=source,
        target=source_target,
        external_id="comparison-target",
    )
    OpinionAspect.objects.filter(analysis__content=review).update(
        target_product="荣耀 X70",
        compared_products=[product.name],
        relation_type="COMPARED_WITH",
    )

    overview_response = api_client.get("/api/v1/dashboard/overview/")
    category_response = api_client.get("/api/v1/dashboard/categories/")
    issue_response = api_client.get("/api/v1/dashboard/issues/")

    assert overview_response.data["ai_analyzed"] == 1
    assert overview_response.data["explicit_issue_feedback"] == 0
    assert category_response.data["results"] == []
    assert issue_response.data["count"] == 0


@pytest.mark.django_db
def test_issue_recent_count_uses_collected_time_fallback(api_client, product, source, source_target):  # type: ignore[no-untyped-def]
    review = create_issue(
        product=product,
        source=source,
        target=source_target,
        external_id="missing-published-at",
    )
    review.published_at = None
    review.save(update_fields=("published_at", "updated_at"))

    response = api_client.get("/api/v1/dashboard/issues/")

    assert response.status_code == 200
    assert response.data["results"][0]["recent_count"] == 1


@pytest.mark.django_db
def test_trends_and_categories_use_distinct_feedback(api_client, dashboard_data):  # type: ignore[no-untyped-def]
    trends_response = api_client.get("/api/v1/dashboard/trends/")
    categories_response = api_client.get("/api/v1/dashboard/categories/")
    assert trends_response.status_code == 200
    assert sum(row["explicit_issues"] for row in trends_response.data["results"]) == 2
    assert categories_response.data["results"][0]["feedback_count"] == 2
    assert categories_response.data["results"][0]["analyzed_denominator"] == 2


@pytest.mark.django_db
@override_settings(DASHBOARD_COMPARISON_MIN_SAMPLE=30)
def test_comparison_uses_analyzed_denominator_and_marks_small_samples(
    api_client: APIClient,
    dashboard_data: ReviewRecord,
    product: Product,
    second_product: Product,
) -> None:
    response = api_client.get(
        "/api/v1/dashboard/comparison/",
        {"left_product_id": product.id, "right_product_id": second_product.id},
    )
    assert response.status_code == 200
    assert response.data["left"]["negative_ratio"] == 1.0
    assert response.data["left"]["ratio_denominator"] == 1
    assert response.data["reliable"] is False
    assert "样本不足" in response.data["reliability_message"]


@pytest.mark.django_db
def test_comparison_returns_selected_child_topics_and_all_issue_rows(
    api_client: APIClient,
    product: Product,
    second_product: Product,
    source: DataSource,
    source_target: SourceTarget,
) -> None:
    review = create_issue(product=product, source=source, target=source_target, external_id="comparison-many-topics")
    analysis = review.structured_analyses.get()
    for topic_code in (
        "NET.CALL",
        "NET.ELEVATOR",
        "NET.BASEMENT",
        "NET.METRO",
        "NET.WEAK_SIGNAL",
        "NET.DATA_INTERRUPTION",
    ):
        aspect = analysis.aspects.first()
        assert aspect is not None
        aspect.pk = None
        aspect.topic_code = topic_code
        aspect.save()

    response = api_client.get(
        "/api/v1/dashboard/comparison/",
        {
            "left_product_id": str(product.id),
            "right_product_id": str(second_product.id),
            "category": "NET",
            "topics": "NET.CELLULAR,NET.CALL",
        },
    )

    assert response.status_code == 200
    assert [item["code"] for item in response.data["topic_comparisons"]] == [
        "NET.CELLULAR",
        "NET.CALL",
    ]
    assert [item["left"]["feedback_count"] for item in response.data["topic_comparisons"]] == [1, 1]
    assert len(response.data["left"]["top_issues"]) == 2

    unfiltered = api_client.get(
        "/api/v1/dashboard/comparison/",
        {"left_product_id": product.id, "right_product_id": second_product.id},
    )
    assert unfiltered.status_code == 200
    assert len(unfiltered.data["left"]["top_issues"]) == 7


@pytest.mark.django_db
def test_comparison_rejects_topic_outside_selected_category(
    api_client: APIClient, product: Product, second_product: Product
) -> None:
    response = api_client.get(
        "/api/v1/dashboard/comparison/",
        {
            "left_product_id": str(product.id),
            "right_product_id": str(second_product.id),
            "category": "NET",
            "topics": "BAT.BATTERY_LIFE",
        },
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_category_drilldown_reports_distinct_parent_feedback_total(api_client, product, source, source_target):  # type: ignore[no-untyped-def]
    review = create_issue(product=product, source=source, target=source_target, external_id="multi-topic")
    analysis = review.structured_analyses.get()
    second_topic = analysis.aspects.get()
    second_topic.pk = None
    second_topic.topic_code = "NET.CALL"
    second_topic.save()

    response = api_client.get(
        "/api/v1/dashboard/issues/",
        {"product_id": product.id, "category": "NET"},
    )

    assert response.status_code == 200
    assert response.data["count"] == 2  # Two child-topic rows.
    assert response.data["feedback_total"] == 1  # One distinct parent-category feedback.
    assert {row["topic_code"] for row in response.data["results"]} == {"NET.CELLULAR", "NET.CALL"}


@pytest.mark.django_db
def test_issue_list_and_detail_trace_original_evidence(api_client, dashboard_data, product):  # type: ignore[no-untyped-def]
    listing = api_client.get("/api/v1/dashboard/issues/", {"product_id": product.id})
    assert listing.status_code == 200
    issue = listing.data["results"][0]
    detail = api_client.get(f"/api/v1/dashboard/issues/{issue['id']}/", {"product_id": product.id})
    assert detail.status_code == 200
    assert detail.data["evidence"][0]["analysis__content_id"] == dashboard_data.id
    assert detail.data["evidence"][0]["evidence_text"] in dashboard_data.content
    assert detail.data["evidence"][0]["analysis__content__source_url"] == dashboard_data.source_url


@pytest.mark.django_db
def test_issue_detail_preserves_search_by_default_and_can_expand_to_all_evidence(
    api_client: APIClient,
    dashboard_data: ReviewRecord,
    product: Product,
    source: DataSource,
    source_target: SourceTarget,
) -> None:
    other = create_issue(
        product=product,
        source=source,
        target=source_target,
        external_id="other-evidence",
    )
    other.content = "另一条普通通信反馈"
    other.save(update_fields=("content", "updated_at"))
    other_analysis = other.structured_analyses.get()
    other_analysis.summary = "普通网络体验"
    other_analysis.save(update_fields=("summary", "updated_at"))
    other_analysis.aspects.update(evidence_text="普通网络体验", phenomenon="普通网络体验")

    search = "信号不稳定"
    listing_params: dict[str, str | int] = {
        "product_id": product.id,
        "category": "NET",
        "severity": "HIGH",
        "search": search,
    }
    listing = api_client.get("/api/v1/dashboard/issues/", listing_params)
    assert listing.status_code == 200
    assert listing.data["count"] == 1
    issue_id = listing.data["results"][0]["id"]
    params: dict[str, str | int] = {
        "product_id": product.id,
        "category": "NET",
        "severity": "HIGH",
        "search": search,
    }

    filtered = api_client.get(f"/api/v1/dashboard/issues/{issue_id}/", params)
    assert filtered.status_code == 200
    assert len(filtered.data["evidence"]) == 1
    assert filtered.data["evidence_scope"] == "filtered"

    expanded = api_client.get(
        f"/api/v1/dashboard/issues/{issue_id}/",
        {**params, "evidence_scope": "all"},
    )
    assert expanded.status_code == 200
    assert len(expanded.data["evidence"]) == 2
    assert expanded.data["evidence_scope"] == "all"

    invalid = api_client.get(
        f"/api/v1/dashboard/issues/{issue_id}/",
        {**params, "evidence_scope": "unknown"},
    )
    assert invalid.status_code == 400


@pytest.mark.django_db
@override_settings(DASHBOARD_WATCH_MIN_COUNT=1, DASHBOARD_WATCH_GROWTH_PERCENT=50)
def test_watchlist_handles_zero_previous_period_as_new(api_client, dashboard_data):  # type: ignore[no-untyped-def]
    response = api_client.get("/api/v1/dashboard/overview/")
    assert response.data["watchlist"]
    assert response.data["watchlist"][0]["is_new"] is True
    assert response.data["watchlist"][0]["growth_rate"] is None


@pytest.mark.django_db
def test_empty_dashboard_is_explicit(api_client):  # type: ignore[no-untyped-def]
    response = api_client.get("/api/v1/dashboard/overview/")
    assert response.status_code == 200
    assert response.data["raw_feedback"] == 0
    assert response.data["ai_analyzed"] == 0
    assert response.data["latest_data_at"] is None


@pytest.mark.django_db
def test_report_generation_is_idempotent_and_has_period(api_client, dashboard_data, product):  # type: ignore[no-untyped-def]
    cutoff = timezone.now().replace(microsecond=0)
    first = generate_report(report_type=ReportType.DAILY, product=product, source=None, period_end=cutoff)
    second = generate_report(report_type=ReportType.DAILY, product=product, source=None, period_end=cutoff)
    assert first.id == second.id
    assert AggregateReport.objects.count() == 1
    assert first.period_end - first.period_start == timedelta(days=1)
    listing = api_client.get("/api/v1/dashboard/reports/")
    detail = api_client.get(f"/api/v1/dashboard/reports/{first.id}/")
    assert listing.data["count"] == 1
    assert detail.data["snapshot"]["top_issues"]


@pytest.mark.django_db
@override_settings(AI_AUTOMATION_ENABLED=False, AI_AUTOMATION_DAILY_TOKEN_BUDGET=1)
@patch("apps.reports.views.current_app")
@patch("apps.reports.views.get_redis_client")
def test_operations_reports_disabled_and_budget_exhaustion(redis_factory, celery_app, api_client, dashboard_data):  # type: ignore[no-untyped-def]
    redis_client = Mock()
    redis_client.ping.return_value = True
    redis_client.get.return_value = str(timezone.now().timestamp())
    redis_factory.return_value = redis_client
    celery_app.control.inspect.return_value.ping.return_value = {"worker": {"ok": "pong"}}
    run = AnalysisRun.objects.first()
    assert run is not None
    run.input_tokens = 2
    run.save(update_fields=("input_tokens", "updated_at"))
    response = api_client.get("/api/v1/dashboard/operations/")
    assert response.status_code == 200
    assert response.data["business_status"]["ai_automation"] == "disabled"
    assert response.data["ai"]["budget_exhausted"] is True
    assert response.data["role_scope"] == "full"


@pytest.mark.django_db
@patch("apps.reports.views.current_app")
@patch("apps.reports.views.get_redis_client")
def test_non_admin_operations_are_sanitized(redis_factory, celery_app):  # type: ignore[no-untyped-def]
    user = get_user_model().objects.create_user(username="viewer", password="password")
    UserProfile.objects.create(user=user, role=UserRole.VIEWER)
    client = APIClient()
    client.force_authenticate(user=user)
    redis_client = Mock()
    redis_client.ping.return_value = True
    redis_client.get.return_value = None
    redis_factory.return_value = redis_client
    celery_app.control.inspect.return_value.ping.return_value = {}
    response = client.get("/api/v1/dashboard/operations/")
    assert response.status_code == 200
    assert response.data["role_scope"] == "summary"
    assert "governance" not in response.data
    assert "api_key" not in str(response.data).lower()
    assert client.get("/api/v1/collection-tasks/").status_code == 403
    assert client.get("/api/v1/ai-configuration/").status_code == 403
    assert client.get("/api/v1/structured-batches/").status_code == 403


@pytest.mark.django_db
def test_anonymous_dashboard_access_is_denied() -> None:
    response = APIClient().get("/api/v1/dashboard/overview/")
    assert response.status_code in (401, 403)


@pytest.mark.django_db
def test_dashboard_visibility_is_independent_and_enforced(api_client, dashboard_data, product, second_product):  # type: ignore[no-untyped-def]
    assert (
        api_client.patch(
            f"/api/v1/products/{second_product.pk}/", {"show_in_dashboard": False}, format="json"
        ).status_code
        == 200
    )
    second_product.refresh_from_db()
    assert second_product.is_active
    assert ReviewRecord.objects.filter(product=second_product).exists()
    user = get_user_model().objects.create_user(username="scope-viewer", password="password")
    UserProfile.objects.create(user=user, role=UserRole.VIEWER)
    client = APIClient()
    client.force_authenticate(user=user)
    for caller in (api_client, client):
        overview_response = caller.get("/api/v1/dashboard/overview/", {"_dashboard_scope": "false"})
        assert overview_response.status_code == 200
        assert overview_response.data["raw_feedback"] == 3
        assert overview_response.data["ai_analyzed"] == 1
        hidden = caller.get("/api/v1/dashboard/overview/", {"product_id": second_product.pk})
        assert hidden.data["raw_feedback"] == 0
        products = caller.get("/api/v1/dashboard/products/").data["results"]
        assert {row["product_id"] for row in products} == {product.pk}
        assert caller.get(f"/api/v1/dashboard/issues/{second_product.pk}:NET.CELLULAR/").status_code == 404
        assert (
            caller.get(
                "/api/v1/dashboard/comparison/", {"left_product_id": product.pk, "right_product_id": second_product.pk}
            ).status_code
            == 400
        )
        communication = caller.get("/api/v1/structured-analyses/communication/", {"product": second_product.pk})
        assert communication.status_code == 200
        assert communication.data["content_count"] == 0
    assert client.get(f"/api/v1/products/{second_product.pk}/").status_code == 404
    assert (
        client.patch(f"/api/v1/products/{product.pk}/", {"show_in_dashboard": False}, format="json").status_code == 403
    )
    assert client.get("/api/v1/reviews/").status_code == 403
    assert client.get("/api/v1/assistant/conversations/").status_code == 200
    from apps.assistant.tools import execute_tool

    rows = execute_tool("list_products", {}, dashboard_scope=True)["products"]
    assert product.pk in {row["id"] for row in rows}
    assert second_product.pk not in {row["id"] for row in rows}
    with pytest.raises(ValueError):
        execute_tool("get_product_overview", {"product_id": second_product.pk}, dashboard_scope=True)
    with pytest.raises(ValueError):
        execute_tool("get_post_detail", {"post_id": 1}, dashboard_scope=True)
    assert client.get("/api/v1/page-preferences/products/").status_code == 403
    assert (
        api_client.put(
            "/api/v1/page-preferences/products/",
            {"entry": "configured", "visibility": "shown", "page_size": "10"},
            format="json",
        ).status_code
        == 200
    )
    assert api_client.get("/api/v1/page-preferences/products/").data["entry"] == "configured"
    assert (
        api_client.patch(
            f"/api/v1/products/{second_product.pk}/", {"show_in_dashboard": True}, format="json"
        ).status_code
        == 200
    )
    assert client.get("/api/v1/dashboard/overview/").data["raw_feedback"] == 4


@pytest.mark.django_db
def test_communication_evidence_is_paginated(api_client, dashboard_data, product, source, source_target):  # type: ignore[no-untyped-def]
    for index in range(23):
        create_issue(
            product=product,
            source=source,
            target=source_target,
            external_id=f"communication-page-{index}",
        )

    first = api_client.get("/api/v1/structured-analyses/communication/", {"page": 1, "page_size": 10})
    second = api_client.get("/api/v1/structured-analyses/communication/", {"page": 2, "page_size": 10})
    last = api_client.get("/api/v1/structured-analyses/communication/", {"page": 3, "page_size": 10})

    assert first.status_code == second.status_code == last.status_code == 200
    assert first.data["evidence"]["count"] == 25
    assert first.data["evidence"]["total_pages"] == 3
    assert first.data["evidence"]["next"] == 2
    assert first.data["evidence"]["previous"] is None
    assert len(first.data["evidence"]["results"]) == 10
    assert len(second.data["evidence"]["results"]) == 10
    assert len(last.data["evidence"]["results"]) == 5
    first_ids = {item["analysis__content_id"] for item in first.data["evidence"]["results"]}
    second_ids = {item["analysis__content_id"] for item in second.data["evidence"]["results"]}
    last_ids = {item["analysis__content_id"] for item in last.data["evidence"]["results"]}
    assert first_ids.isdisjoint(second_ids)
    assert first_ids.isdisjoint(last_ids)
    assert second_ids.isdisjoint(last_ids)
    assert second.data["evidence"]["previous"] == 1
    assert last.data["evidence"]["next"] is None


@pytest.mark.django_db
def test_communication_evidence_rejects_invalid_pagination(api_client):  # type: ignore[no-untyped-def]
    for params in ({"page": 0}, {"page_size": 0}, {"page": "invalid"}):
        response = api_client.get("/api/v1/structured-analyses/communication/", params)
        assert response.status_code == 400
        assert response.data["error_code"] == "INVALID_PAGINATION"
