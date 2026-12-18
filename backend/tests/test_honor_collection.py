from datetime import UTC, datetime

import pytest
from collectors.base import (
    BaseCollector,
    CollectionRequest,
    CollectorTarget,
    NormalizedReview,
    RawPage,
    RawRecord,
    ValidationResult,
)

from apps.collection.models import CollectionStatus, CollectionTask, CollectionTaskType
from apps.collection.services.collection_runner import run_collection
from apps.products.models import Product
from apps.reviews.models import ReviewRecord
from apps.sources.models import DataSource, SourceTarget, SourceType, TargetType


class FixtureHonorCollector(BaseCollector):
    def validate_target(self, target: CollectorTarget) -> ValidationResult:
        del target
        return ValidationResult(is_valid=True)

    def fetch_page(self, request: CollectionRequest) -> RawPage:
        page_kind = request.checkpoint.metadata.get("page_kind")
        return RawPage(
            content=(
                '<div id="threadlist" data-topic-id="595"></div>'
                if page_kind == "topic"
                else '<div class="wapFirstThread">fixture</div>'
            ),
            fetched_at=datetime.now(UTC),
            checkpoint=request.checkpoint,
            metadata={
                **request.checkpoint.metadata,
                "request_url": request.target.target_url,
                "http_status": 200,
                "elapsed_ms": 1,
            },
        )

    def parse_records(self, raw_page: RawPage) -> list[RawRecord]:
        if raw_page.metadata["page_kind"] == "topic":
            return [
                RawRecord(
                    external_id="thread_link:10001",
                    record_type="THREAD_LINK",
                    payload={
                        "thread_id": "10001",
                        "thread_url": "https://club.honor.com/cn/thread-10001-1-1.html",
                        "title": "荣耀Power2 真实体验",
                        "topic_tags": ["#荣耀Power2#"],
                    },
                )
            ]
        published_at = datetime(2026, 1, 19, 10, 0, tzinfo=UTC)
        return [
            RawRecord(
                external_id="thread:10001",
                record_type="THREAD",
                payload={
                    "title": "荣耀Power2 真实体验",
                    "content": "楼主真实正文",
                    "published_at": published_at,
                    "author_role_text": "LV7",
                    "source_url": "https://club.honor.com/cn/thread-10001-1-1.html",
                    "raw_data": {"topic_tags": ["#荣耀Power2#"]},
                },
            ),
            RawRecord(
                external_id="honor_post:20001",
                record_type="REPLY",
                payload={
                    "parent_external_id": "thread:10001",
                    "content": "官方真实回复",
                    "published_at": published_at,
                    "author_role_text": "荣耀答答团",
                    "source_url": "https://club.honor.com/cn/thread-10001-1-1.html#pid20001",
                    "raw_data": {},
                },
            ),
        ]

    def normalize_record(self, raw_record: RawRecord) -> NormalizedReview:
        role = "OFFICIAL" if raw_record.payload["author_role_text"] == "荣耀答答团" else "USER"
        record_type = "OFFICIAL_REPLY" if role == "OFFICIAL" else raw_record.record_type
        return NormalizedReview(
            external_id=raw_record.external_id,
            parent_external_id=raw_record.payload.get("parent_external_id"),
            record_type=record_type,
            title=raw_record.payload.get("title", ""),
            content=raw_record.payload["content"],
            published_at=raw_record.payload["published_at"],
            author_role=role,
            is_official=role == "OFFICIAL",
            source_url=raw_record.payload["source_url"],
            raw_data=raw_record.payload["raw_data"],
        )


@pytest.fixture
def honor_source_target(product: Product) -> SourceTarget:
    source, _ = DataSource.objects.update_or_create(
        code="HONOR_CLUB",
        defaults={"name": "荣耀俱乐部", "source_type": SourceType.COMMUNITY},
    )
    target, _ = SourceTarget.objects.update_or_create(
        source=source,
        name="荣耀Power2官方话题",
        defaults={
            "product": product,
            "target_type": TargetType.COMMUNITY,
            "target_url": "https://club.honor.com/cn/threadtopic-595-1.html",
            "external_id": "topic:595",
            "config_json": {"topic_id": 595, "max_topic_pages": 1, "max_threads": 10},
        },
    )
    return target


@pytest.mark.django_db
def test_runner_persists_checkpoint_and_deduplicates_second_run(
    honor_source_target: SourceTarget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collector = FixtureHonorCollector()
    monkeypatch.setattr("apps.collection.services.collection_runner.get_collector", lambda _source_code: collector)
    task = CollectionTask.objects.create(source_target=honor_source_target, requested_limit=1)

    first = run_collection(task.id)
    task.refresh_from_db()

    assert first.inserted_records == 2
    assert task.status == CollectionStatus.SUCCESS
    assert task.last_checkpoint["topic_page"] == 1
    assert task.last_checkpoint["thread_index"] == 1
    assert task.last_checkpoint["last_thread_id"] == "10001"
    assert task.last_checkpoint["phase"] == "incremental"
    assert task.last_checkpoint["incremental_total_pages"] == 1
    assert task.last_checkpoint["incremental_thread_limit"] == 1
    assert task.last_checkpoint["incremental_processed_threads"] == 1
    assert ReviewRecord.objects.count() == 2

    task.transition_to(CollectionStatus.PENDING)
    task.last_checkpoint = {}
    task.save(update_fields=("status", "last_checkpoint", "updated_at"))
    second = run_collection(task.id)
    task.refresh_from_db()

    assert second.inserted_records == 0
    assert second.skipped_records == 2
    assert task.skipped_count == 2
    assert ReviewRecord.objects.count() == 2


class KnownBoundaryHonorCollector(FixtureHonorCollector):
    def __init__(self) -> None:
        self.thread_fetches = 0

    def fetch_page(self, request: CollectionRequest) -> RawPage:
        if request.checkpoint.metadata.get("page_kind") == "thread":
            self.thread_fetches += 1
        return super().fetch_page(request)

    def parse_records(self, raw_page: RawPage) -> list[RawRecord]:
        if raw_page.metadata["page_kind"] == "topic":
            return [
                RawRecord(
                    external_id=f"thread_link:{thread_id}",
                    record_type="THREAD_LINK",
                    payload={
                        "thread_id": str(thread_id),
                        "thread_url": f"https://club.honor.com/cn/thread-{thread_id}-1-1.html",
                        "title": "荣耀Power2 已知帖子",
                        "topic_tags": ["#荣耀Power2#"],
                        "reply_count": "10",
                    },
                )
                for thread_id in range(1, 26)
            ]
        thread_id = str(raw_page.metadata["thread_id"])
        published_at = datetime(2026, 1, 19, 10, 0, tzinfo=UTC)
        return [
            RawRecord(
                external_id=f"thread:{thread_id}",
                record_type="THREAD",
                payload={
                    "title": "荣耀Power2 已知帖子",
                    "content": f"已知帖子 {thread_id}",
                    "published_at": published_at,
                    "author_role_text": "LV7",
                    "source_url": f"https://club.honor.com/cn/thread-{thread_id}-1-1.html",
                    "raw_data": {"thread_id": thread_id, "topic_tags": ["#荣耀Power2#"]},
                },
            )
        ]


@pytest.mark.django_db
def test_incremental_scans_configured_window_despite_known_threads(
    honor_source_target: SourceTarget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collector = KnownBoundaryHonorCollector()
    monkeypatch.setattr("apps.collection.services.collection_runner.get_collector", lambda _source_code: collector)
    honor_source_target.config_json = {"topic_id": 595, "max_topic_pages": 1, "max_threads": 30}
    honor_source_target.save(update_fields=("config_json", "updated_at"))
    now = datetime.now(UTC)
    ReviewRecord.objects.bulk_create(
        [
            ReviewRecord(
                source=honor_source_target.source,
                source_target=honor_source_target,
                product=honor_source_target.product,
                external_id=f"thread:{thread_id}",
                record_type="THREAD",
                title="荣耀Power2 已知帖子",
                content=f"已知帖子 {thread_id}",
                content_hash=f"{thread_id:064d}",
                raw_data={},
                published_at=now,
                collected_at=now,
            )
            for thread_id in range(1, 26)
        ]
    )
    task = CollectionTask.objects.create(
        source_target=honor_source_target,
        task_type=CollectionTaskType.INCREMENTAL,
        requested_limit=25,
    )

    summary = run_collection(task.id)
    task.refresh_from_db()

    assert summary.scanned_threads == 25
    assert summary.known_threads == 25
    assert not summary.stopped_at_known_boundary
    assert collector.thread_fetches == 25
    assert task.known_threads == 25
    assert not task.stopped_at_known_boundary


@pytest.mark.django_db
def test_incremental_retries_known_thread_when_published_time_is_missing(
    honor_source_target: SourceTarget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collector = KnownBoundaryHonorCollector()
    monkeypatch.setattr("apps.collection.services.collection_runner.get_collector", lambda _source_code: collector)
    honor_source_target.config_json = {
        "topic_id": 595,
        "max_topic_pages": 1,
        "max_threads": 30,
        "incremental_deep_scan_every": 48,
    }
    honor_source_target.save(update_fields=("config_json", "updated_at"))

    now = datetime.now(UTC)
    previous = CollectionTask.objects.create(
        source_target=honor_source_target,
        task_type=CollectionTaskType.INCREMENTAL,
        status=CollectionStatus.SUCCESS,
        finished_at=now,
        last_checkpoint={"reply_count_snapshot": {str(value): 10 for value in range(1, 26)}},
    )
    assert previous.status == CollectionStatus.SUCCESS
    ReviewRecord.objects.bulk_create(
        [
            ReviewRecord(
                source=honor_source_target.source,
                source_target=honor_source_target,
                product=honor_source_target.product,
                external_id=f"thread:{thread_id}",
                record_type="THREAD",
                title="荣耀Power2 已知帖子",
                content=f"已知帖子 {thread_id}",
                content_hash=f"{thread_id:064d}",
                raw_data=(
                    {
                        "thread_id": str(thread_id),
                        "published_at_parse_reason": "source_time_missing",
                    }
                    if thread_id == 1
                    else {"thread_id": str(thread_id)}
                ),
                published_at=None if thread_id == 1 else now,
                collected_at=now,
            )
            for thread_id in range(1, 26)
        ]
    )

    task = CollectionTask.objects.create(
        source_target=honor_source_target,
        task_type=CollectionTaskType.INCREMENTAL,
        requested_limit=25,
    )
    while task.id % 48 == 0:
        task = CollectionTask.objects.create(
            source_target=honor_source_target,
            task_type=CollectionTaskType.INCREMENTAL,
            requested_limit=25,
        )

    summary = run_collection(task.id)

    assert summary.scanned_threads == 25
    assert collector.thread_fetches == 1
    refreshed = ReviewRecord.objects.get(source=honor_source_target.source, external_id="thread:1")
    assert refreshed.published_at == datetime(2026, 1, 19, 10, 0, tzinfo=UTC)
    assert "published_at_parse_reason" not in refreshed.raw_data
    assert ReviewRecord.objects.count() == 25

