"""Resumable Honor FULL discovery, detail collection, retry and verification."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from collectors.base import BaseCollector, CollectionCheckpoint, CollectionRequest, CollectorError, CollectorTarget
from collectors.honor_club.date_parser import parse_honor_datetime
from collectors.honor_club.normalizer import is_product_related
from collectors.honor_club.parser import (
    extract_forum_page_count,
    extract_thread_page_count,
    extract_topic_page_count,
    is_valid_thread_page,
    is_valid_topic_page,
)
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import parse_http_date_safe

from apps.collection.models import CollectionDiscoveredThread, CollectionTargetState, CollectionTask, DiscoveryStatus
from apps.collection.services.orchestration import refresh_source_lease
from apps.collection.services.review_persistence import persist_review
from apps.reviews.models import PendingHonorReview, ReviewDiscovery, ReviewRecord
from apps.reviews.services.thread_tree import parse_human_count
from apps.sources.models import SourceTarget


@dataclass(frozen=True)
class FullChunkResult:
    checkpoint: dict[str, Any]
    inserted: int
    duplicates: int
    failed: int
    continuation_required: bool
    verified: bool
    report: dict[str, Any]


def _config_int(config: dict[str, Any], key: str, default: int, maximum: int) -> int:
    try:
        value = int(config.get(key, default))
    except (TypeError, ValueError):
        value = default
    return min(max(value, 1), maximum)


def _raw_text(page: Any) -> str:
    return page.content.decode("utf-8", errors="replace") if isinstance(page.content, bytes) else page.content


def _thread_request(target: CollectorTarget, item: CollectionDiscoveredThread, page: int) -> CollectionRequest:
    thread_target = CollectorTarget(
        source_code=target.source_code,
        product_code=target.product_code,
        target_url=item.thread_url,
        external_id=target.external_id,
        config=target.config,
    )
    return CollectionRequest(
        target=thread_target,
        checkpoint=CollectionCheckpoint(
            page=page,
            metadata={
                "page_kind": "thread",
                "thread_id": item.thread_id,
                "listing_data": item.listing_data,
            },
        ),
    )


@dataclass
class ThreadProgress:
    inserted: int = 0
    duplicates: int = 0


def _collect_one_thread(
    *,
    source_target: SourceTarget,
    collector: BaseCollector,
    target: CollectorTarget,
    item: CollectionDiscoveredThread,
    execution_token: UUID,
    progress: ThreadProgress,
) -> tuple[bool, bool]:
    from apps.collection.services.collection_runner import check_collection_stop

    check_collection_stop(item.task_id, execution_token)
    start_page = max(item.next_reply_page, 1)
    pages = item.expected_reply_pages
    first_page = None
    if start_page == 1:
        first_page = collector.fetch_page(_thread_request(target, item, 1))
        check_collection_stop(item.task_id, execution_token)
        first_html = _raw_text(first_page)
        if not is_valid_thread_page(first_html):
            raise CollectorError(f"帖子 {item.thread_id} 返回异常页面", code="INVALID_THREAD_PAGE", retryable=True)
        pages = extract_thread_page_count(first_html, thread_id=item.thread_id)
        with transaction.atomic():
            check_collection_stop(item.task_id, execution_token)
            item.expected_reply_pages = pages
            item.save(update_fields=("expected_reply_pages", "updated_at"))
    if pages < start_page:
        return True, True

    page_budget = _config_int(target.config, "full_chunk_reply_pages", 20, 100)
    end_page = min(pages, start_page + page_budget - 1)
    aliases = [str(value) for value in target.config.get("product_aliases", [])]
    excluded_aliases = [str(value) for value in target.config.get("excluded_product_aliases", [])]
    product_match = True
    for page_number in range(start_page, end_page + 1):
        check_collection_stop(item.task_id, execution_token)
        raw_page = (
            first_page
            if page_number == 1 and first_page is not None
            else collector.fetch_page(_thread_request(target, item, page_number))
        )
        html = _raw_text(raw_page)
        if not is_valid_thread_page(html):
            raise CollectorError(
                f"帖子 {item.thread_id} 第 {page_number} 页返回异常页面",
                code="INVALID_THREAD_PAGE",
                retryable=True,
            )
        records = collector.parse_records(raw_page)
        if not records:
            raise CollectorError(f"帖子 {item.thread_id} 第 {page_number} 页无记录", code="EMPTY_THREAD")
        if page_number == 1 and source_target.product_id is not None:
            thread_payload = records[0].payload
            raw_data = thread_payload.get("raw_data", {})
            topic_tags = raw_data.get("topic_tags", []) if isinstance(raw_data, dict) else []
            product_match = is_product_related(
                title=str(thread_payload.get("title", "")),
                content=str(thread_payload.get("content", "")),
                topic_tags=[str(value) for value in topic_tags] if isinstance(topic_tags, list) else [],
                aliases=aliases,
                excluded_aliases=excluded_aliases,
            )
            if not product_match:
                return False, True
        with transaction.atomic():
            locked = CollectionTask.objects.select_for_update().get(pk=item.task_id)
            if locked.execution_token != execution_token:
                from apps.collection.services.orchestration import StaleCollectionExecution

                raise StaleCollectionExecution("评论页执行代次已失效")
            check_collection_stop(item.task_id, execution_token)
            for raw_record in records if page_number == 1 else records[1:]:
                result = persist_review(source_target, collector.normalize_record(raw_record))
                if result.inserted:
                    progress.inserted += 1
                elif result.review is not None:
                    progress.duplicates += 1
            item.reply_pages_scanned += 1
            item.next_reply_page = page_number + 1
            item.save(update_fields=("reply_pages_scanned", "next_reply_page", "updated_at"))
            refresh_source_lease(item.task_id, execution_token)
    return product_match, item.next_reply_page > pages


def _reuse_complete_thread(task: CollectionTask, source_target: SourceTarget, item: CollectionDiscoveredThread) -> bool:
    """Reuse only a previously completed thread with an exact, unchanged reply count."""
    if task.last_checkpoint.get("historical_backfill") or source_target.config_json.get("refresh_existing_threads"):
        return False
    if item.next_reply_page != 1 or item.attempts:
        return False
    raw_count = str(item.listing_data.get("reply_count", "")).strip().replace(",", "")
    if len(raw_count) > 9 or not raw_count.isascii() or not raw_count.isdecimal():
        return False
    listed = int(raw_count)
    previous = CollectionDiscoveredThread.objects.filter(
        task__source_target__source_id=source_target.source_id,
        thread_id=item.thread_id,
        status=DiscoveryStatus.SUCCESS,
        expected_reply_pages__gt=0,
    ).exclude(task=task)
    if source_target.product_id is not None:
        previous = previous.filter(task__source_target=source_target)
    prior = previous.order_by("-updated_at", "-id").first()
    if (
        prior is None
        or prior.next_reply_page <= prior.expected_reply_pages
        or prior.source_reported_reply_count != listed
    ):
        return False
    records = ReviewRecord.objects.filter(source_id=source_target.source_id)
    if source_target.product_id is not None:
        records = records.filter(product_id=source_target.product_id)
    main_id = f"thread:{item.thread_id}"
    main = records.filter(record_type="THREAD", external_id=main_id).first()
    replies = records.filter(record_type__in=("REPLY", "OFFICIAL_REPLY"), raw_data__thread_id=item.thread_id)
    reply_ids = set(replies.values_list("external_id", flat=True))
    # Unclassified content is already durably stored, not a failed network
    # collection. Count it by external ID without double-counting rematched rows.
    pending_ids: set[str] = set()
    pending_main = False
    if source_target.product_id is None:
        pending = PendingHonorReview.objects.filter(source_id=source_target.source_id)
        # Pending rows have one owning entrance and no ReviewDiscovery relation.
        # Reuse them only for the same entrance until offline rematching.
        pending = pending.filter(source_target=source_target)
        pending_main = pending.filter(external_id=main_id, payload__record_type="THREAD").exists()
        pending_ids = set(
            pending.filter(
                payload__raw_data__thread_id=item.thread_id,
                payload__record_type__in=("REPLY", "OFFICIAL_REPLY"),
            ).values_list("external_id", flat=True)
        )
    if (main is None and not pending_main) or len(reply_ids | pending_ids) != listed:
        return False
    # Old tasks counted only normalized replies. The prior complete-page
    # checkpoint plus the exact current union is sufficient evidence for reuse.
    if source_target.product_id is not None and prior.collected_reply_count != listed:
        return False
    # Preserve the original owner while recording this additional discovery.
    evidence = {
        key: item.listing_data[key]
        for key in ("forum_id", "forum_category", "forum_category_id", "topic_tags", "topic_name")
        if key in item.listing_data
    }
    ids = list(replies.exclude(source_target=source_target).values_list("id", flat=True))
    if main is not None and main.source_target_id != source_target.id:
        ids.append(main.pk)
    discoveries = [
        ReviewDiscovery(review_id=review_id, source_target=source_target, listing_evidence=evidence)
        for review_id in ids
    ]
    ReviewDiscovery.objects.bulk_create(discoveries, ignore_conflicts=True)
    item.expected_reply_pages = prior.expected_reply_pages
    item.next_reply_page = prior.expected_reply_pages + 1
    item.source_reported_reply_count = listed
    item.collected_reply_count = len(reply_ids)
    item.listing_data = {**item.listing_data, "reused_existing": True}
    return True


def _verification_report(task: CollectionTask, checkpoint: dict[str, Any], retry_count: int) -> dict[str, Any]:
    discovered = task.discovered_threads.count()
    success = task.discovered_threads.filter(status=DiscoveryStatus.SUCCESS).count()
    skipped = task.discovered_threads.filter(status=DiscoveryStatus.SKIPPED).count()
    blocked = list(
        task.discovered_threads.filter(status=DiscoveryStatus.BLOCKED_SKIPPED).values(
            "thread_id", "thread_url", "attempts", "last_error", "next_reply_page"
        )
    )
    failed_details: list[dict[str, Any]] = []
    for row in task.discovered_threads.filter(status=DiscoveryStatus.FAILED).values(
        "thread_id", "thread_url", "attempts", "last_error", "next_reply_page", "listing_data__title"
    ):
        detail: dict[str, Any] = dict(row)
        detail["title"] = detail.pop("listing_data__title") or ""
        failed_details.append(detail)
    failed_items = [detail["thread_id"] for detail in failed_details]
    pending = task.discovered_threads.filter(status=DiscoveryStatus.PENDING).count()
    reply_pages = sum(task.discovered_threads.values_list("reply_pages_scanned", flat=True))
    source_replies = sum(
        value or 0 for value in task.discovered_threads.values_list("source_reported_reply_count", flat=True)
    )
    collected_replies = sum(task.discovered_threads.values_list("collected_reply_count", flat=True))
    discrepancies = (
        task.discovered_threads.filter(
            status=DiscoveryStatus.SUCCESS,
            source_reported_reply_count__isnull=False,
        )
        .exclude(source_reported_reply_count=models_collected_reply_count())
        .count()
    )
    expected_pages = int(checkpoint.get("expected_topic_pages", 0))
    scanned_pages = int(checkpoint.get("scanned_topic_pages", 0))
    # Only isolated detail-fetch failures may be accepted after all retries.
    # Never waive discovery gaps, pending work, unknown exceptions or a site-wide block.
    failed_count = len(failed_items)
    max_attempts = _config_int(task.source_target.config_json, "full_thread_max_attempts", 4, 5)
    isolated_codes = {"HTTP_ERROR", "HTTP_5XX", "INVALID_THREAD_PAGE", "EMPTY_THREAD", "INVALID_CONTENT_TYPE"}
    isolated_failures = all(
        detail["attempts"] >= max_attempts
        and (
            str(detail["last_error"]).partition(":")[0] in isolated_codes
            or (
                str(detail["last_error"]).startswith("HTTP_STATUS:")
                and any(f"(HTTP {code})" in str(detail["last_error"]) for code in (401, 404, 410))
            )
        )
        for detail in failed_details
    )
    accessible_count = discovered - len(blocked)
    exception_limit = min(20, accessible_count // 1000)
    pages_complete = expected_pages > 0 and scanned_pages == expected_pages
    accounted = discovered == success + skipped + len(blocked) + failed_count and pending == 0
    strict_verified = pages_complete and accounted and not failed_items and (not blocked or success + skipped > 0)
    tolerated = (
        not checkpoint.get("historical_backfill")
        and task.task_type == "FULL"
        and pages_complete
        and accounted
        and success > 0
        and 0 < failed_count <= exception_limit
        and isolated_failures
    )
    if checkpoint.get("historical_backfill"):
        strict_verified = discovered > 0 and discovered == success + len(blocked) and pending == 0
    verified = strict_verified or tolerated
    with_exceptions = verified and bool(blocked or failed_items)
    warnings: list[str] = []
    if tolerated:
        warnings.append(f"{failed_count} 个帖子重试后仍无法采集; 已记录待补采详情, 全量基线带例外通过。")

    if blocked:
        warnings.append(f"{len(blocked)} 个帖子因访问权限限制跳过；不影响本次可访问范围的采集成功状态。")  # noqa: RUF001
    if discrepancies:
        warnings.append("来源回复数与已采集回复数存在差异；该指标仅诊断，不作为失败条件。")  # noqa: RUF001
    return {
        "expected_topic_pages": expected_pages,
        "scanned_topic_pages": scanned_pages,
        "discovered_threads": discovered,
        "product_matched_threads": success,
        "product_skipped_threads": skipped,
        "access_blocked_skipped_threads": len(blocked),
        "access_blocked_thread_details": blocked,
        "accessible_scope_verified": strict_verified,
        "verification_outcome": (
            "COMPLETED_WITH_EXCEPTIONS" if with_exceptions else "COMPLETE" if verified else "FAILED"
        ),
        "accepted_unresolved_threads": failed_count if tolerated else 0,
        "isolated_failure_limit": exception_limit,
        "pending_thread_count": pending,
        "all_discovered_threads_accessible": not blocked and not failed_items and pending == 0,
        "thread_details_success": success,
        "fast_skipped_threads": task.discovered_threads.filter(listing_data__reused_existing=True).count(),
        "thread_details_failed": len(failed_items),
        "reply_pages_scanned": reply_pages,
        "source_reported_reply_count": source_replies,
        "collected_reply_count": collected_replies,
        "reply_count_discrepancies": discrepancies,
        "retry_count": retry_count,
        "unresolved_thread_ids": failed_items,
        "unresolved_thread_details": failed_details,
        "unresolved_pages": [],
        "completion_verified": verified,
        "verification_warnings": warnings,
    }


def models_collected_reply_count() -> Any:
    """F-expression kept in a helper so report code stays readable."""

    from django.db.models import F

    return F("collected_reply_count")


LIMIT_CODES = {"CHALLENGE_PAGE", "HTTP_429", "HTTP_403"}


class ForumRecovery:
    """Back off individual pages without holding the worker or a source lease."""

    def __init__(self, task: CollectionTask, checkpoint: dict[str, Any]) -> None:
        self.task = task
        self.checkpoint = checkpoint
        checkpoint.pop("resume_at", None)
        self.pages: dict[str, dict[str, Any]] = checkpoint.get("deferred_pages", {})
        self.hours = task.source_target.collection_state.recovery_hours if task.source_target.product_id is None else 1

    def defer(self, previous: dict[str, Any], error: CollectorError) -> dict[str, Any]:
        now = timezone.now()
        hours = min(8, 2 * previous["hours"] if previous else self.hours)
        due = now + timedelta(hours=hours)
        code = error.code
        retry_after = getattr(error, "retry_after", "").strip()
        if retry_after:
            if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 10:
                due = max(due, now + timedelta(seconds=int(retry_after)))
            elif (timestamp := parse_http_date_safe(retry_after)) is not None:
                due = max(due, datetime.fromtimestamp(timestamp, tz=now.tzinfo))
        streak = self.checkpoint.get("limit_streak", 0) + 1
        self.checkpoint["limit_streak"] = streak
        if code in {"HTTP_429", "HTTP_403"} or streak >= 2:
            self.checkpoint["resume_at"] = due.isoformat()
        return {
            "hours": hours,
            "due": due.isoformat(),
            "code": code,
            "first_blocked": previous.get("first_blocked", now.isoformat()),
            "attempts": previous.get("attempts", 0) + 1,
        }

    def success(self, previous: dict[str, Any] | None) -> None:
        self.checkpoint.pop("limit_streak", None)
        if previous:
            self.hours = previous["hours"]
            CollectionTargetState.objects.filter(source_target_id=self.task.source_target_id).update(
                recovery_hours=self.hours
            )
            self.checkpoint["last_recovery"] = {**previous, "recovered_at": timezone.now().isoformat()}

    def due_page(self) -> int | None:
        if not self.pages:
            return None
        key = min(self.pages, key=lambda k: self.pages[k]["due"])
        return int(key) if datetime.fromisoformat(self.pages[key]["due"]) <= timezone.now() else None


def run_honor_full_chunk(
    *,
    task: CollectionTask,
    source_target: SourceTarget,
    collector: BaseCollector,
    target: CollectorTarget,
) -> FullChunkResult:
    from apps.collection.services.collection_runner import (
        CollectionPauseRequested,
        CollectionStopRequested,
        check_collection_stop,
    )
    from apps.collection.services.orchestration import StaleCollectionExecution

    check_collection_stop(task.id, task.execution_token)
    if task.execution_token is None:
        raise RuntimeError("采集任务缺少执行代次令牌")
    execution_token = task.execution_token
    checkpoint = dict(task.last_checkpoint or {})
    phase = str(checkpoint.get("phase", "discovery"))
    inserted = duplicates = failed = 0
    retry_count = int(checkpoint.get("retry_count", 0))
    config = target.config
    shared = source_target.product_id is None
    if shared:
        disk = shutil.disk_usage("/")
        minimum_gib = _config_int(config, "min_free_gib", 5, 100)
        if disk.free < minimum_gib * 1024**3 or disk.used * 10 >= disk.total * 9:
            raise CollectionPauseRequested("DISK_GUARD: 磁盘空间低于采集阈值; 检查点已保留")
        range_start = parse_date(str(config["start_date"])) if config.get("start_date") else None
        range_end = parse_date(str(config["end_date"])) if config.get("end_date") else None
        if range_start and range_end and range_start > range_end:
            raise CollectorError("采集开始日期晚于结束日期", code="INVALID_DATE_RANGE")
    else:
        range_start = range_end = None

    # A worker can stop between saving a limit and finishing its chunk.
    if checkpoint.get("resume_at") and datetime.fromisoformat(checkpoint["resume_at"]) > timezone.now():
        return FullChunkResult(checkpoint, inserted, duplicates, failed, True, False, {})
    recovery = ForumRecovery(task, checkpoint)
    if recovery.due_page() is not None:
        phase = "discovery"
    if phase == "discovery":
        next_page = int(checkpoint.get("next_topic_page", 1))
        page_chunk = _config_int(config, "full_chunk_topic_pages", 10, 100)
        expected_pages = int(checkpoint.get("expected_topic_pages", 0))
        page_count_reliable = bool(checkpoint.get("topic_page_count_reliable", False))
        scanned_pages = int(checkpoint.get("scanned_topic_pages", 0))
        fallback_limit = _config_int(config, "full_fallback_max_topic_pages", 1000, 10000)
        for _ in range(page_chunk):
            check_collection_stop(task.id, task.execution_token)
            retry_page = recovery.due_page()
            if shared and retry_page is None and expected_pages and next_page > expected_pages:
                phase = checkpoint["phase"] = "collection"
                break
            page_number = retry_page or next_page
            try:
                raw_page = collector.fetch_page(
                    CollectionRequest(
                        target=target,
                        checkpoint=CollectionCheckpoint(
                            page=page_number,
                            metadata={"page_kind": "topic", "topic_id": config.get("topic_id", 595)},
                        ),
                    )
                )
            except CollectorError as exc:
                if not shared or exc.code not in LIMIT_CODES:
                    raise
                check_collection_stop(task.id, execution_token)
                key = str(page_number)
                entry = recovery.defer(recovery.pages.get(key, {}), exc)
                recovery.pages[key] = entry
                checkpoint["deferred_pages"] = recovery.pages
                if not expected_pages:
                    checkpoint["resume_at"] = entry["due"]
                elif retry_page is None:
                    next_page += 1
                    checkpoint["next_topic_page"] = next_page
                CollectionTask.objects.filter(pk=task.pk, execution_token=execution_token).update(
                    last_checkpoint=checkpoint
                )
                if checkpoint.get("resume_at"):
                    return FullChunkResult(checkpoint, inserted, duplicates, failed, True, False, {})
                continue
            check_collection_stop(task.id, execution_token)
            html = _raw_text(raw_page)
            if shared:
                from urllib.parse import urlparse

                forum_id = int(raw_page.metadata["forum_id"])
                query = urlparse(str(raw_page.metadata["request_url"])).query
                if page_number == 1:
                    advertised = extract_forum_page_count(html, forum_id=forum_id, query=query)
                    if advertised is None:
                        raise CollectorError("无法确认版块分页边界", code="FORUM_PAGINATION_UNKNOWN")
                    if task.task_type == "INCREMENTAL":
                        expected_pages = min(advertised, task.requested_pages or 5)
                    else:
                        expected_pages = advertised
                    forum_limit = _config_int(config, "full_forum_max_pages", 10000, 100000)
                    if expected_pages > forum_limit:
                        raise CollectorError(
                            f"版块计划采集 {expected_pages} 页超过安全上限 {forum_limit} 页。"
                            "请核实分页后调整 full_forum_max_pages",
                            code="FORUM_PAGE_LIMIT",
                        )
                    page_count_reliable = True
            elif not is_valid_topic_page(html):
                raise CollectorError(
                    f"话题第 {page_number} 页不是有效内容页", code="INVALID_TOPIC_PAGE", retryable=True
                )
            if page_number == 1 and not shared:
                expected_pages = extract_topic_page_count(html, topic_id=int(config.get("topic_id", 595)))
            records = collector.parse_records(raw_page)
            if shared and not records:
                raise CollectorError("版块页面未返回可识别帖子", code="INVALID_FORUM_PAGE")
            if page_number == 1 and not shared:
                page_count_reliable = expected_pages > 1 or not records
                if not page_count_reliable:
                    expected_pages = 0
            if not records and page_count_reliable and page_number <= expected_pages:
                if page_number == 1 and expected_pages == 1:
                    scanned_pages = 1
                    checkpoint.update(
                        {
                            "phase": "collection",
                            "expected_topic_pages": 1,
                            "scanned_topic_pages": 1,
                            "topic_page_count_reliable": True,
                        }
                    )
                    phase = "collection"
                    CollectionTask.objects.filter(pk=task.pk, execution_token=execution_token).update(
                        last_checkpoint=checkpoint
                    )
                    break
                raise CollectorError(f"话题第 {page_number} 页应有帖子但解析为空", code="EMPTY_TOPIC_PAGE")
            if not records and not page_count_reliable:
                expected_pages = scanned_pages
                checkpoint.update(
                    {
                        "phase": "collection",
                        "expected_topic_pages": expected_pages,
                        "scanned_topic_pages": scanned_pages,
                        "topic_page_count_reliable": False,
                    }
                )
                phase = "collection"
                CollectionTask.objects.filter(pk=task.pk, execution_token=execution_token).update(
                    last_checkpoint=checkpoint
                )
                break
            created_on_page = 0
            with transaction.atomic():
                check_collection_stop(task.id, execution_token)
                for position, record in enumerate(records):
                    data = dict(record.payload)
                    if range_start or range_end:
                        published = parse_honor_datetime(
                            str(data.get("published_at_raw", "")), reference=raw_page.fetched_at
                        )
                        if published is not None and (
                            (range_start and published.date() < range_start)
                            or (range_end and published.date() > range_end)
                        ):
                            continue
                    # A delayed page can overlap an already processed or deferred thread.
                    discover = (
                        CollectionDiscoveredThread.objects.get_or_create
                        if retry_page
                        else CollectionDiscoveredThread.objects.update_or_create
                    )
                    _, created = discover(
                        task=task,
                        thread_id=str(data["thread_id"]),
                        defaults={
                            "topic_page": page_number,
                            "position": position,
                            "thread_url": str(data["thread_url"]),
                            "listing_data": data,
                        },
                    )
                    created_on_page += int(created)
                if not page_count_reliable and page_number > 1 and created_on_page == 0:
                    expected_pages = scanned_pages
                    checkpoint.update(
                        {
                            "phase": "collection",
                            "expected_topic_pages": expected_pages,
                            "scanned_topic_pages": scanned_pages,
                            "topic_page_count_reliable": False,
                        }
                    )
                    phase = "collection"
                    CollectionTask.objects.filter(pk=task.pk, execution_token=execution_token).update(
                        last_checkpoint=checkpoint
                    )
                    break
                if shared:
                    recovery.success(recovery.pages.pop(str(page_number), None))
                next_page = max(next_page, page_number + 1)
                scanned_pages = next_page - 1 - len(recovery.pages)
                checkpoint.update(
                    {
                        "phase": "discovery",
                        "next_topic_page": next_page,
                        "expected_topic_pages": expected_pages,
                        "scanned_topic_pages": scanned_pages,
                        "topic_page_count_reliable": page_count_reliable,
                    }
                )
                if page_count_reliable and next_page > expected_pages and recovery.due_page() is None:
                    checkpoint.update({"phase": "collection", "current_thread_id": ""})
                    CollectionTask.objects.filter(pk=task.pk, execution_token=execution_token).update(
                        last_checkpoint=checkpoint
                    )
                    phase = "collection"
                    break
                CollectionTask.objects.filter(pk=task.pk, execution_token=execution_token).update(
                    last_checkpoint=checkpoint
                )
                if not page_count_reliable and page_number >= fallback_limit:
                    raise CollectorError(
                        f"话题页数无法可靠解析; 扫描达到安全上限 {fallback_limit}",
                        code="TOPIC_PAGE_LIMIT",
                    )
        if phase == "discovery":
            return FullChunkResult(checkpoint, inserted, duplicates, failed, True, False, {})

    if phase in ("collection", "retry"):
        # Finish the first pass before retrying failed threads.
        max_attempts = _config_int(config, "full_thread_max_attempts", 4, 5)
        chunk_size = _config_int(config, "full_chunk_threads", 20, 100)
        CollectionTask.objects.filter(pk=task.pk, execution_token=execution_token).update(last_checkpoint=checkpoint)
        if phase == "collection":
            candidates_query = task.discovered_threads.filter(status=DiscoveryStatus.PENDING)
        else:
            candidates_query = task.discovered_threads.filter(status=DiscoveryStatus.FAILED, attempts__lt=max_attempts)
        order = ["attempts", "topic_page", "position"]
        if shared:
            from django.db.models import Case, Value, When

            priority = [str(item) for item in config.get("category_priority", [])][:20]
            if priority:
                categories = Case(
                    *(
                        When(listing_data__forum_category_id=category, then=Value(index))
                        for index, category in enumerate(priority)
                    ),
                    default=Value(len(priority)),
                )
                candidates_query = candidates_query.annotate(category_order=categories)
                order.insert(1, "category_order")
        if shared:
            candidates_query = candidates_query.exclude(retry_at__gt=timezone.now())
            candidates_query = candidates_query.order_by(F("retry_at").asc(nulls_last=True), *order)
        else:
            candidates_query = candidates_query.order_by(*order)
        candidates = list(candidates_query[:chunk_size])
        for item in candidates:
            check_collection_stop(task.id, task.execution_token)
            checkpoint["current_thread_id"] = item.thread_id
            was_retry = item.status == DiscoveryStatus.FAILED or item.retry_at is not None
            progress = ThreadProgress()
            start_page = item.next_reply_page
            previous = item.listing_data.pop("_access_retry", {})
            item.retry_at = None
            with transaction.atomic():
                check_collection_stop(task.id, execution_token)
                if "known_existing" not in item.listing_data:
                    known = ReviewRecord.objects.filter(
                        source_id=source_target.source_id,
                        record_type="THREAD",
                        external_id=f"thread:{item.thread_id}",
                    ).exists()
                    if not known and shared:
                        known = PendingHonorReview.objects.filter(
                            source_id=source_target.source_id,
                            external_id=f"thread:{item.thread_id}",
                        ).exists()
                    item.listing_data = {**item.listing_data, "known_existing": known}
                    item.save(update_fields=("listing_data", "updated_at"))
                CollectionTask.objects.filter(pk=task.pk, execution_token=execution_token).update(
                    last_checkpoint=checkpoint
                )
            try:
                with transaction.atomic():
                    locked = CollectionTask.objects.select_for_update().get(pk=task.pk)
                    if locked.execution_token != execution_token:
                        raise StaleCollectionExecution("帖子执行代次已失效")
                    check_collection_stop(task.id, task.execution_token)
                    if not previous and _reuse_complete_thread(task, source_target, item):
                        item.status = DiscoveryStatus.SUCCESS
                        item.last_error = ""
                        item.save()
                        refresh_source_lease(task.id, execution_token)
                        continue
                matched, completed = _collect_one_thread(
                    progress=progress,
                    source_target=source_target,
                    collector=collector,
                    target=target,
                    item=item,
                    execution_token=execution_token,
                )
                if shared:
                    recovery.success(previous)
                inserted += progress.inserted
                duplicates += progress.duplicates
                if not completed:
                    item.status = DiscoveryStatus.PENDING
                elif matched:
                    item.status = DiscoveryStatus.SUCCESS
                    item.source_reported_reply_count = parse_human_count(item.listing_data.get("reply_count"))
                    replies = ReviewRecord.objects.filter(
                        source=source_target.source,
                        record_type__in=("REPLY", "OFFICIAL_REPLY"),
                        raw_data__thread_id=item.thread_id,
                    )
                    if not shared:
                        replies = replies.filter(product=source_target.product)
                    item.collected_reply_count = replies.count()
                else:
                    item.status = DiscoveryStatus.SKIPPED
                item.last_error = ""
            except (CollectionPauseRequested, CollectionStopRequested, StaleCollectionExecution):
                raise
            except Exception as exc:
                if shared and isinstance(exc, CollectorError) and exc.code in LIMIT_CODES:
                    with transaction.atomic():
                        check_collection_stop(task.id, execution_token)
                        # Earlier reply pages have committed even if a later page is limited.
                        inserted += progress.inserted
                        duplicates += progress.duplicates
                        if item.next_reply_page > start_page:
                            recovery.success(previous)
                            previous = {}
                        entry = recovery.defer(previous, exc)
                        # A repeatedly limited detail must not keep the entrance alive forever.
                        # Preserve its error and reply checkpoint for explicit backfill.
                        if entry["attempts"] >= max_attempts:
                            item.attempts = max(item.attempts, max_attempts)
                            item.status = DiscoveryStatus.FAILED
                            item.retry_at = None
                            item.last_error = f"{exc.code}: {exc}"
                            item.save()
                            failed += 1
                            if was_retry:
                                retry_count += 1
                            checkpoint["retry_count"] = retry_count
                            if checkpoint.get("resume_at"):
                                return FullChunkResult(checkpoint, inserted, duplicates, failed, True, False, {})
                            continue
                        item.retry_at = datetime.fromisoformat(entry["due"])
                        item.listing_data["_access_retry"] = entry
                        item.last_error = f"{exc.code}: {exc}"
                        item.status = DiscoveryStatus.PENDING
                        item.save()
                        checkpoint["phase"] = "collection"
                        CollectionTask.objects.filter(pk=task.pk, execution_token=execution_token).update(
                            last_checkpoint=checkpoint
                        )
                    if checkpoint.get("resume_at"):
                        return FullChunkResult(checkpoint, inserted, duplicates, failed, True, False, {})
                    continue
                item.attempts += 1
                error_code = str(getattr(exc, "code", "COLLECTION_ERROR")).upper()
                # A permission error on an individual detail page is terminal for
                # that thread, not for the entrance. Do not retry it automatically.
                # Generic information pages still need bounded retries.
                blocked_codes = {
                    "HTTP_401",
                    "HTTP_403",
                    "AUTH_REQUIRED",
                    "LOGIN_REQUIRED",
                    "LOGIN_WALL",
                    "PERMISSION_DENIED",
                    "ACCESS_DENIED",
                    "BLOCKED_PERMISSION_PAGE",
                }
                # These two historical Honor Power2 threads were confirmed as HTTP 200
                # information/block pages in production acceptance. Treat only this
                # specific response code for these IDs as access-blocked; never mask
                # generic parser, network, or topic failures.
                known_blocked_info_threads = {"30417234", "29949239"}
                access_blocked = (
                    error_code in blocked_codes
                    or (error_code == "BLOCKED_INFO_PAGE" and item.attempts >= max_attempts)
                    or (
                        error_code in {"BLOCKED_INFO_PAGE", "INVALID_THREAD_PAGE"}
                        and str(item.thread_id) in known_blocked_info_threads
                    )
                )
                item.status = DiscoveryStatus.BLOCKED_SKIPPED if access_blocked else DiscoveryStatus.FAILED
                item.last_error = f"{error_code}: {exc}"
                if item.status != DiscoveryStatus.BLOCKED_SKIPPED:
                    failed += 1
            with transaction.atomic():
                check_collection_stop(task.id, execution_token)
                item.save()
            if was_retry:
                retry_count += 1
            checkpoint["retry_count"] = retry_count
        checkpoint["current_thread_id"] = ""
        pending = task.discovered_threads.filter(status=DiscoveryStatus.PENDING)
        if pending.exclude(retry_at__gt=timezone.now()).exists():
            checkpoint["phase"] = "collection"
            return FullChunkResult(checkpoint, inserted, duplicates, failed, True, False, {})
        retryable = task.discovered_threads.filter(status=DiscoveryStatus.FAILED, attempts__lt=max_attempts)
        eligible = retryable.exclude(retry_at__gt=timezone.now()) if shared else retryable
        if eligible.exists():
            checkpoint["phase"] = "retry"
            return FullChunkResult(checkpoint, inserted, duplicates, failed, True, False, {})
        due_times = [entry["due"] for entry in recovery.pages.values()]
        if shared:
            next_failed = retryable.filter(retry_at__gt=timezone.now()).order_by("retry_at").values_list("retry_at", flat=True).first()
            if next_failed:
                due_times.append(next_failed.isoformat())
        first_retry = pending.order_by("retry_at").values_list("retry_at", flat=True).first()
        if first_retry:
            due_times.append(first_retry.isoformat())
        if due_times:
            checkpoint.update(phase="collection", resume_at=min(due_times))
            return FullChunkResult(checkpoint, inserted, duplicates, failed, True, False, {})
        checkpoint["phase"] = "verification"

    report = _verification_report(task, checkpoint, retry_count)
    if shared:
        report["scope"] = "advertised_pages" if task.task_type == "FULL" else "overlap_window"
        report["disk_guard"] = "OK"
    return FullChunkResult(
        checkpoint={**checkpoint, "phase": "completed", "completed": True},
        inserted=inserted,
        duplicates=duplicates,
        failed=failed,
        continuation_required=False,
        verified=bool(report["completion_verified"]),
        report=report,
    )
