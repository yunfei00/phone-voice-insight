from __future__ import annotations

import json
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

import pytest
from collectors.base import CollectorError, NormalizedReview
from collectors.honor_club.client import HonorHttpResponse
from collectors.honor_club.post_content import is_legacy_attachment_placeholder
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.analysis.models import (
    AnalysisBatch,
    AnalysisRun,
    StructuredManualDisposition,
    StructuredPoolMember,
    StructuredRunStatus,
)
from apps.analysis.services.history_repair import AUDIT_KEY, HistoryRepairBusy, repair_honor_history
from apps.analysis.services.model_pool import RAW_HISTORY_REPAIR_VERSION, _coordinator_claim, claim_item
from apps.analysis.services.raw_workbench import automatic_candidates
from apps.assistant.models import AssistantModelProfile
from apps.collection.models import CollectionSourceLease
from apps.collection.services.orchestration import (
    CollectionSourceBusy,
    acquire_history_repair_lease,
    acquire_source_lease,
    create_collection_task,
    release_history_repair_lease,
)
from apps.collection.services.review_persistence import build_content_hash, persist_review
from apps.products.models import Product
from apps.reviews.models import ReviewQuality, ReviewRecord
from apps.sources.models import DataSource, SourceTarget

OLD_BODY = "IMG_001.jpg (1 MB, 下载次数: 0)"
TITLE = "荣耀Power2信号不稳定"
PAGE = "https://club.honor.com/cn/thread-100-1-1.html"
HTML = """
<h1 id="thread_subject">荣耀Power2信号不稳定</h1>
<div id="post_100"><div id="postmessage_100">
<div class="imagebox"><img src="/images/IMG_001.jpg">
<span>IMG_001.jpg (1 MB, 下载次数: 0)</span></div></div></div>
<div id="post_101"><div id="postmessage_101">
<div class="imagebox"><img src="/images/reply.png"></div></div></div>
<div id="post_102"><div id="postmessage_102">不是目标回复</div></div>
"""


@pytest.fixture
def honor_target(product: Product) -> SourceTarget:
    source = DataSource.objects.get(code="HONOR_CLUB")
    return SourceTarget.objects.create(
        source=source,
        product=product,
        name="history repair",
        target_type="TOPIC",
        target_url="https://club.honor.com/cn/threadtopic-595-1.html",
    )


def _review(
    target: SourceTarget,
    *,
    external_id: str = "thread:100",
    record_type: str = "THREAD",
    title: str = TITLE,
    content: str = OLD_BODY,
    source_url: str = PAGE,
    raw_data: dict[str, object] | None = None,
) -> ReviewRecord:
    result = persist_review(
        target,
        NormalizedReview(
            external_id=external_id,
            parent_external_id=None if record_type == "THREAD" else "thread:100",
            record_type=record_type,
            title=title,
            content=content,
            source_url=source_url,
            raw_data=raw_data or {},
        ),
    )
    assert result.review is not None
    return result.review


def _failed(review: ReviewRecord) -> AnalysisRun:
    return AnalysisRun.objects.create(
        content=review,
        status=StructuredRunStatus.FAILED,
        provider="fake",
        model="fake",
        configuration_hash="f" * 64,
        input_hash="f" * 64,
        evidence_source_version="content-v1",
        error_code="STRUCTURED_VALIDATION_FAILED",
        error_message="aspects[0].evidence offset mismatch",
    )


@pytest.mark.parametrize(
    ("body", "hint", "expected"),
    [
        (OLD_BODY, False, True),
        ("IMG_001.jpg\n(1 MB, 下载次数: 3)\n上传于 2026-12-01 10:00", False, True),
        ("IMG_001.jpg", False, False),
        ("IMG_001.jpg", True, True),
        ("信号差\n" + OLD_BODY, True, False),
        ("图片下载", False, False),
        ("手机拍照不清楚", True, False),
    ],
)
def test_legacy_attachment_detector(body: str, hint: bool, expected: bool) -> None:
    assert is_legacy_attachment_placeholder(body, image_hint=hint) is expected


@pytest.mark.django_db
def test_preview_and_local_repair_preserve_original_and_runs(honor_target: SourceTarget) -> None:
    review = _review(honor_target)
    old_hash = review.content_hash
    run = _failed(review)
    preview = repair_honor_history(review_ids=[review.pk])
    assert preview["dry_run"]
    assert preview["candidate_count"] == 1
    assert preview["items"][0]["local_text_repair"]
    review.refresh_from_db()
    assert review.content == OLD_BODY
    assert AUDIT_KEY not in review.raw_data
    with patch("apps.analysis.services.history_repair.HonorClubClient.get_html") as fetch:
        done = repair_honor_history(review_ids=[review.pk], apply=True)
        fetch.assert_not_called()
    assert done["repaired_ids"] == [review.pk]
    review.refresh_from_db()
    run.refresh_from_db()
    assert review.title == review.content == TITLE
    assert review.raw_data["has_image"] is True
    assert review.raw_data["image_attachments"] == []
    assert review.raw_data["parsed_text_source"] == "title"
    assert review.raw_data[AUDIT_KEY]["original_content"] == OLD_BODY
    assert review.raw_data[AUDIT_KEY]["original_content_hash"] == old_hash
    assert review.content_hash == build_content_hash(
        "HONOR_CLUB",
        NormalizedReview(external_id=review.external_id, parent_external_id=None, record_type="THREAD", content=TITLE),
    )
    assert run.evidence_source_text == OLD_BODY
    assert run.status == StructuredRunStatus.FAILED
    assert repair_honor_history(review_ids=[review.pk], apply=True)["repaired_ids"] == []


@pytest.mark.django_db
def test_reply_never_adopts_thread_title(honor_target: SourceTarget) -> None:
    reply = _review(honor_target, external_id="honor_post:101", record_type="REPLY")
    assert repair_honor_history(review_ids=[reply.pk], apply=True)["repaired_ids"] == [reply.pk]
    reply.refresh_from_db()
    assert reply.content == ""
    assert reply.title == TITLE
    assert not reply.raw_data["has_analyzable_text"]


@pytest.mark.django_db
def test_protection_of_success_manual_and_real_text(honor_target: SourceTarget) -> None:
    succeeded = _review(honor_target)
    run = _failed(succeeded)
    run.status = StructuredRunStatus.SUCCEEDED
    run.save(update_fields=["status"])
    manual = _review(honor_target, external_id="thread:101")
    StructuredManualDisposition.objects.create(content=manual, status="DEFERRED")
    governed = _review(honor_target, external_id="thread:102")
    ReviewQuality.objects.create(
        review=governed, manual_override=True, processor_version="test", processed_at=timezone.now()
    )
    mixed = _review(honor_target, external_id="thread:103", content="真实评论\n" + OLD_BODY)
    result = repair_honor_history(review_ids=[succeeded.pk, manual.pk, governed.pk, mixed.pk], apply=True)
    assert result["candidate_count"] == 0
    for review in (succeeded, manual, governed, mixed):
        review.refresh_from_db()
        assert AUDIT_KEY not in review.raw_data


@pytest.mark.django_db
def test_recover_only_exact_floors_with_one_page_request(honor_target: SourceTarget) -> None:
    first = _review(honor_target)
    reply = _review(honor_target, external_id="honor_post:101", record_type="REPLY", source_url=PAGE + "#pid101")
    missing = _review(honor_target, external_id="honor_post:999", record_type="REPLY", source_url=PAGE + "#pid999")
    with patch("apps.analysis.services.history_repair.HonorClubClient.get_html") as fetch:
        fetch.return_value = HonorHttpResponse(HTML, PAGE, 200, 10)
        result = repair_honor_history(review_ids=[first.pk, reply.pk, missing.pk], apply=True, refetch=True)
        fetch.assert_called_once_with(PAGE, request_interval_seconds=3.0)
    assert result["fetched_pages"] == 1
    assert ReviewRecord.objects.filter(source_target=honor_target).count() == 3
    first.refresh_from_db()
    reply.refresh_from_db()
    missing.refresh_from_db()
    assert first.raw_data["image_attachments"] == [{"url": "https://club.honor.com/images/IMG_001.jpg"}]
    assert reply.raw_data["image_attachments"] == [{"url": "https://club.honor.com/images/reply.png"}]
    assert reply.content == ""
    assert missing.raw_data["image_attachments"] == []
    assert result["items"][-1]["refetch_result"] == "FLOOR_NOT_FOUND_OR_CHANGED"


@pytest.mark.django_db
def test_refetch_rejects_untrusted_url_and_stops_after_access_block(honor_target: SourceTarget) -> None:
    unsafe = _review(
        honor_target,
        external_id="honor_post:101",
        record_type="REPLY",
        source_url="https://example.org/cn/thread-100-1-1.html",
    )
    first = _review(honor_target)
    second = _review(honor_target, external_id="thread:200")
    with patch("apps.analysis.services.history_repair.HonorClubClient.get_html") as fetch:
        fetch.side_effect = CollectorError("blocked", code="HTTP_429")
        result = repair_honor_history(review_ids=[unsafe.pk, first.pk, second.pk], apply=True, refetch=True)
        fetch.assert_called_once_with(PAGE, request_interval_seconds=3.0)
    assert result["fetch_stopped"]
    assert [item["refetch_result"] for item in result["items"]] == ["NO_VERIFIED_PAGE", "HTTP_429", "FETCH_STOPPED"]


@pytest.mark.django_db
def test_retry_exact_ids_and_human_takeover(honor_target: SourceTarget, api_client) -> None:  # type: ignore[no-untyped-def]
    del api_client
    user = get_user_model().objects.get(username="test-admin")
    profile = AssistantModelProfile.objects.create(
        user=user, name="vision", provider="fake", model="vision", supports_vision=True
    )
    member = StructuredPoolMember.objects.create(profile=profile)
    first = _review(honor_target)
    _failed(first)
    untouched = _review(honor_target, external_id="thread:999", content="正常文本")
    with (
        patch("apps.analysis.services.history_repair.HonorClubClient.get_html") as fetch,
        patch("apps.analysis.tasks.run_structured_pool_cycle.delay") as dispatch,
    ):
        fetch.return_value = HonorHttpResponse(HTML, PAGE, 200, 10)
        report = repair_honor_history(
            review_ids=[first.pk, untouched.pk], apply=True, refetch=True, enqueue_user_id=user.pk
        )
        assert report["queued_ids"] == [first.pk]
        batch = AnalysisBatch.objects.get(pk=report["batch_ids"][0])
        dispatch.assert_called_once_with(batch.pk)
    assert batch.corpus_version == RAW_HISTORY_REPAIR_VERSION
    item = batch.pool_items.get()
    assert item.content_id == first.pk
    assert item.prefer_vision
    assert not item.force_reclassify
    assert _coordinator_claim(batch.pk, "coordinator")
    StructuredManualDisposition.objects.create(content=first, status="DEFERRED")
    assert claim_item(batch.pk, "coordinator", member.pk) is None
    item.refresh_from_db()
    assert item.status == "SKIPPED"
    batch.status = "FAILED"
    batch.save(update_fields=["status"])
    item.status = "FAILED"
    item.save(update_fields=["status"])
    assert not automatic_candidates().filter(pk=first.pk).exists()


@pytest.mark.django_db
def test_retry_requires_vision_or_explicit_text_fallback(honor_target: SourceTarget, api_client) -> None:  # type: ignore[no-untyped-def]
    del api_client
    user = get_user_model().objects.get(username="test-admin")
    profile = AssistantModelProfile.objects.create(user=user, name="text", provider="fake", model="text")
    StructuredPoolMember.objects.create(profile=profile)
    review = _review(honor_target)
    pure_image = _review(honor_target, external_id="honor_post:101", record_type="REPLY")
    with patch("apps.analysis.tasks.run_structured_pool_cycle.delay"):
        waiting = repair_honor_history(apply=True, enqueue_user_id=user.pk)
        assert waiting["queued_ids"] == []
        result = repair_honor_history(apply=True, enqueue_user_id=user.pk, allow_text_fallback=True)
        assert result["queued_ids"] == [review.pk]
    assert pure_image.pk not in result["queued_ids"]
    batch = AnalysisBatch.objects.get(pk=result["batch_ids"][0])
    batch.status = "FAILED"
    batch.save(update_fields=["status"])
    batch.pool_items.update(status="FAILED")
    repeated = repair_honor_history(apply=True, enqueue_user_id=user.pk, allow_text_fallback=True)
    assert repeated["queued_ids"] == []


@pytest.mark.django_db
def test_cursor_and_legacy_evidence_candidate(honor_target: SourceTarget) -> None:
    first = _review(honor_target, external_id="thread:99", content="用户正文")
    _failed(first)
    second = _review(honor_target)
    first_report = repair_honor_history(limit=1)
    assert first_report["items"][0]["id"] == first.pk
    assert "LEGACY_EVIDENCE_MISMATCH" in first_report["items"][0]["reasons"]
    assert first_report["has_more"]
    next_report = repair_honor_history(after_id=first_report["next_after_id"], limit=1)
    assert next_report["items"][0]["id"] == second.pk


@pytest.mark.django_db
def test_source_lease_prevents_concurrent_collection(honor_target: SourceTarget) -> None:
    task = create_collection_task(source_target=honor_target, task_type="FULL")
    token = uuid4()
    acquire_history_repair_lease(honor_target.source_id, token)
    try:
        with pytest.raises(CollectionSourceBusy):
            acquire_source_lease(task, uuid4())
    finally:
        release_history_repair_lease(honor_target.source_id, token)
    acquire_source_lease(task, uuid4())
    with pytest.raises(CollectionSourceBusy):
        repair_honor_history(apply=True, review_ids=[_review(honor_target).pk])
    assert CollectionSourceLease.objects.get(source=honor_target.source).owner_task_id == task.pk


@pytest.mark.django_db
def test_active_batch_blocks_repair(honor_target: SourceTarget) -> None:
    review = _review(honor_target)
    AnalysisBatch.objects.create(
        product=review.product,
        source=review.source,
        corpus_version="raw-analysis-v1",
        provider="MODEL_POOL",
        model_name="pool",
        prompt_version="structured_analysis_v1",
        dry_run=False,
    )
    with pytest.raises(HistoryRepairBusy):
        repair_honor_history(apply=True)
    review.refresh_from_db()
    assert review.content == OLD_BODY


@pytest.mark.django_db
def test_command_default_dry_run_and_flag_validation(honor_target: SourceTarget) -> None:
    review = _review(honor_target)
    output = StringIO()
    call_command("repair_honor_history", "--review-id", str(review.pk), stdout=output)
    assert json.loads(output.getvalue())["dry_run"]
    with pytest.raises(CommandError):
        call_command("repair_honor_history", "--refetch")
    with pytest.raises(CommandError):
        call_command("repair_honor_history", "--apply", "--enqueue")
