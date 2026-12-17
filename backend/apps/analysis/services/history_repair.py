"""Bounded, explicit repair of historical Honor attachment and evidence failures."""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

from collectors.base import CollectorError, NormalizedReview
from collectors.honor_club.client import HonorClubClient, validate_honor_url
from collectors.honor_club.normalizer import normalize_honor_record
from collectors.honor_club.parser import is_valid_thread_page, parse_thread_page
from collectors.honor_club.post_content import is_legacy_attachment_placeholder
from django.core.cache import cache
from django.db import transaction
from django.db.models import OuterRef, QuerySet, Subquery
from django.utils import timezone

from apps.analysis.models import (
    AnalysisBatch,
    AnalysisBatchStatus,
    AnalysisRun,
    AnalysisStatus,
    StructuredManualDisposition,
    StructuredPoolMember,
    StructuredRunStatus,
)
from apps.analysis.services.evidence_text import EVIDENCE_SOURCE_VERSION, build_analysis_text
from apps.analysis.services.model_pool import RAW_HISTORY_REPAIR_VERSION, prepare_pool_batch
from apps.analysis.services.raw_workbench import active_batches
from apps.analysis.services.vision_input import attachment_urls, has_image
from apps.assistant.service_health import service_cooling
from apps.collection.services.orchestration import (
    acquire_history_repair_lease,
    release_history_repair_lease,
    renew_history_repair_lease,
    shared_collection_allowed,
)
from apps.collection.services.review_persistence import build_content_hash
from apps.reviews.models import RecordType, ReviewQuality, ReviewRecord, VoiceAutomationSetting
from apps.sources.models import DataSource

logger = logging.getLogger(__name__)
AUDIT_KEY = "honor_history_repair_v1"
SOURCE = "HONOR_CLUB"
ATTACHMENT_VERSION = "honor-attachments-v1"
ATTACHMENT_KEYS = (
    "attachment_parse_version",
    "has_image",
    "image_count",
    "image_attachments",
    "has_analyzable_text",
    "parsed_text_source",
)
SOURCE_FAILURES = {"SOURCE_IMAGE_UNAVAILABLE", "SOURCE_VISION_MODEL_REQUIRED", "SOURCE_NO_ANALYZABLE_TEXT"}
SUCCESS = (StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED)
ADMISSION_LOCK = "structured-raw-admission"
THREAD_PATH = re.compile(r"^/cn/thread-(\d+)-(\d+)-1\.html$")
BLOCKING_ERRORS = {
    "HTTP_403",
    "HTTP_429",
    "CHALLENGE_PAGE",
    "LOGIN_WALL",
    "HTTP_ERROR",
    "HTTP_5XX",
    "BLOCKED_PERMISSION_PAGE",
    "BLOCKED_INFO_PAGE",
    "UNEXPECTED_REDIRECT",
}


class HistoryRepairBusy(RuntimeError):
    """Repair requires an idle structured analysis queue."""


def _raw(review: ReviewRecord) -> dict[str, Any]:
    return review.raw_data if isinstance(review.raw_data, dict) else {}


def _marker(data: dict[str, Any]) -> dict[str, Any]:
    value = data.get(AUDIT_KEY)
    return dict(value) if isinstance(value, dict) else {}


def _image_hint(data: dict[str, Any]) -> bool:
    count = data.get("image_count")
    return has_image(data) or (isinstance(count, int) and not isinstance(count, bool) and count > 0)


def _protected(queryset: QuerySet[ReviewRecord]) -> QuerySet[ReviewRecord]:
    return (
        queryset.exclude(structured_runs__status__in=SUCCESS)
        .exclude(analyses__status=AnalysisStatus.SUCCESS)
        .exclude(pk__in=StructuredManualDisposition.objects.values("content_id"))
        .exclude(pk__in=ReviewQuality.objects.filter(manual_override=True).values("review_id"))
    )


def _own_title(review: ReviewRecord) -> str:
    return review.title if review.record_type == RecordType.THREAD else ""


@dataclass(frozen=True)
class Candidate:
    review: ReviewRecord
    placeholder: bool
    image: bool
    refetch: bool
    reasons: list[str]


def _candidate(review: ReviewRecord) -> Candidate | None:
    data = _raw(review)
    image = _image_hint(data)
    placeholder = is_legacy_attachment_placeholder(review.content, image_hint=image)
    image = image or placeholder
    code = getattr(review, "last_failure_code", "") or ""
    message = (getattr(review, "last_failure_message", "") or "").lower()
    refetch = image and (placeholder or not attachment_urls(data) or code == "SOURCE_IMAGE_UNAVAILABLE")
    reasons = []
    if placeholder:
        reasons.append("ATTACHMENT_PLACEHOLDER")
    if refetch:
        reasons.append("IMAGE_REFERENCE_REPAIR")
    if (
        code == "STRUCTURED_VALIDATION_FAILED"
        and getattr(review, "last_failure_version", "") != EVIDENCE_SOURCE_VERSION
        and "evidence" in message
        and "mismatch" in message
        and _own_title(review).strip()
    ):
        reasons.append("LEGACY_EVIDENCE_MISMATCH")
    if image and code in SOURCE_FAILURES:
        reasons.append("SOURCE_FAILURE")
    marker = _marker(data)
    if marker and not marker.get("retry_batch_id"):
        reasons.append("PREVIOUS_REPAIR")
    return Candidate(review, placeholder, image, refetch, reasons) if reasons else None


def _scan(
    *, product_id: int | None, review_ids: list[int], after_id: int, limit: int, scan_limit: int
) -> tuple[list[Candidate], dict[str, Any]]:
    queryset = ReviewRecord.objects.filter(
        source__code=SOURCE,
        record_type__in=(RecordType.THREAD, RecordType.REPLY, RecordType.OFFICIAL_REPLY),
        pk__gt=after_id,
    )
    if product_id is not None:
        queryset = queryset.filter(product_id=product_id)
    if review_ids:
        queryset = queryset.filter(pk__in=review_ids)
    latest = (
        AnalysisRun.objects.filter(content_id=OuterRef("pk"), status=StructuredRunStatus.FAILED)
        .exclude(error_code__startswith="SKIPPED_")
        .order_by("-pk")
    )
    queryset = (
        _protected(queryset)
        .annotate(
            last_failure_code=Subquery(latest.values("error_code")[:1]),
            last_failure_message=Subquery(latest.values("error_message")[:1]),
            last_failure_version=Subquery(latest.values("evidence_source_version")[:1]),
        )
        .order_by("pk")
    )
    candidates: list[Candidate] = []
    scanned = 0
    cursor = after_id
    for review in queryset.iterator(chunk_size=250):
        scanned += 1
        cursor = review.pk
        candidate = _candidate(review)
        if candidate is not None:
            candidates.append(candidate)
        if len(candidates) >= limit or scanned >= scan_limit:
            break
    return candidates, {
        "scanned": scanned,
        "candidate_count": len(candidates),
        "next_after_id": cursor,
        "has_more": queryset.filter(pk__gt=cursor).exists(),
        "reasons": dict(Counter(reason for candidate in candidates for reason in candidate.reasons)),
    }


def _page_url(review: ReviewRecord) -> str:
    hint = str(_raw(review).get("thread_id") or "")
    if review.record_type == RecordType.THREAD:
        match = re.fullmatch(r"thread:(\d+)", review.external_id or "")
        if not match or (hint and hint != match.group(1)):
            return ""
        return f"https://club.honor.com/cn/thread-{match.group(1)}-1-1.html"
    if not review.external_id:
        return ""
    try:
        parsed = urlsplit(review.source_url)
        url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
    except ValueError:
        return ""
    match = THREAD_PATH.fullmatch(parsed.path)
    if not match or not validate_honor_url(url)[0]:
        return ""
    thread_id = match.group(1)
    if hint and hint != thread_id:
        return ""
    if review.parent_external_id.startswith("thread:") and review.parent_external_id != f"thread:{thread_id}":
        return ""
    return url


class ReferenceFetcher:
    def __init__(self, *, source_id: int, token: UUID, max_pages: int) -> None:
        self.source_id = source_id
        self.token = token
        self.max_pages = max_pages
        self.client = HonorClubClient()
        self.pages: dict[str, tuple[list[NormalizedReview], str]] = {}
        self.stopped = False

    def fetch(self, review: ReviewRecord) -> tuple[NormalizedReview | None, str]:
        url = _page_url(review)
        if not url:
            return None, "NO_VERIFIED_PAGE"
        target = review.source_target
        if not target.is_active or not target.source.is_active or not shared_collection_allowed(target):
            return None, "SOURCE_NOT_AUTHORIZED"
        if url not in self.pages:
            if self.stopped:
                return None, "FETCH_STOPPED"
            if len(self.pages) >= self.max_pages:
                return None, "PAGE_LIMIT"
            try:
                interval = max(3.0, float(target.config_json.get("request_interval_seconds", 3)))
            except (TypeError, ValueError):
                interval = 3.0
            if not interval <= 60:
                return None, "SOURCE_INTERVAL_TOO_LONG"
            renew_history_repair_lease(self.source_id, self.token)
            try:
                response = self.client.get_html(url, request_interval_seconds=interval)
                if response.url != url or not is_valid_thread_page(response.text):
                    raise CollectorError("unverified thread page", code="INVALID_THREAD_PAGE")
                match = THREAD_PATH.fullmatch(urlsplit(url).path)
                assert match is not None
                parsed = parse_thread_page(response.text, thread_id=match.group(1), thread_url=url, listing_data={})
                self.pages[url] = ([normalize_honor_record(row) for row in parsed], "")
            except CollectorError as exc:
                self.pages[url] = ([], exc.code)
                if exc.code in BLOCKING_ERRORS:
                    self.stopped = True
            except (TypeError, ValueError):
                self.pages[url] = ([], "PARSE_ERROR")
            renew_history_repair_lease(self.source_id, self.token)
        records, error = self.pages[url]
        if error:
            return None, error
        matches = [
            record
            for record in records
            if record.external_id == review.external_id and record.record_type == review.record_type
        ]
        if len(matches) != 1:
            return None, "FLOOR_NOT_FOUND_OR_CHANGED"
        record = matches[0]
        if review.record_type == RecordType.THREAD:
            if not record.title.strip() or (review.title.strip() and record.title.strip() != review.title.strip()):
                return None, "FLOOR_NOT_FOUND_OR_CHANGED"
        elif review.parent_external_id and record.parent_external_id != review.parent_external_id:
            return None, "FLOOR_NOT_FOUND_OR_CHANGED"
        return (record, "REFERENCES_RECOVERED") if attachment_urls(record.raw_data) else (None, "NO_HTTPS_REFERENCE")


def _values(candidate: Candidate, fetched: NormalizedReview | None) -> tuple[str, dict[str, Any]]:
    review = candidate.review
    data = dict(_raw(review))
    content = _own_title(review) if candidate.placeholder else review.content
    if candidate.placeholder or (candidate.image and data.get("attachment_parse_version") != ATTACHMENT_VERSION):
        count = data.get("image_count")
        data.update(
            attachment_parse_version=ATTACHMENT_VERSION,
            has_image=True,
            image_count=count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 1,
            image_attachments=data.get("image_attachments", []) if attachment_urls(data) else [],
            parsed_text_source="title" if candidate.placeholder and content else "body" if content else "none",
        )
    if fetched is not None:
        for key in ATTACHMENT_KEYS:
            if key in fetched.raw_data:
                data[key] = fetched.raw_data[key]
        if candidate.placeholder and fetched.raw_data.get("parsed_text_source") == "body":
            content = fetched.content
        elif not candidate.placeholder:
            data["parsed_text_source"] = "body" if content else "title" if _own_title(review) else "none"
    if candidate.image:
        data["has_analyzable_text"] = bool(
            build_analysis_text(title=review.title, content=content, record_type=review.record_type).strip()
        )
    return content, data


@transaction.atomic
def _apply(candidate: Candidate, fetched: NormalizedReview | None) -> tuple[str, int | None]:
    review = ReviewRecord.objects.select_for_update().get(pk=candidate.review.pk)
    if (
        review.updated_at != candidate.review.updated_at
        or not _protected(ReviewRecord.objects.filter(pk=review.pk)).exists()
        or active_batches().exists()
    ):
        return "SKIPPED_CHANGED_OR_BUSY", None
    content, data = _values(candidate, fetched)
    if content == review.content and data == _raw(review):
        return "UNCHANGED", review.pk
    marker = _marker(_raw(review))
    marker.setdefault("original_content", review.content)
    marker.setdefault("original_content_hash", review.content_hash)
    marker.update(repaired_at=timezone.now().isoformat(), retry_batch_id=None)
    data[AUDIT_KEY] = marker
    fields = ["raw_data", "updated_at"]
    if content != review.content:
        AnalysisRun.objects.filter(content=review, evidence_source_text__isnull=True).update(
            evidence_source_text=review.content
        )
        review.content = content
        review.content_hash = build_content_hash(
            SOURCE,
            NormalizedReview(
                external_id=review.external_id,
                parent_external_id=review.parent_external_id,
                record_type=review.record_type,
                content=content,
                published_at=review.published_at,
            ),
        )
        fields.extend(("content", "content_hash"))
    review.raw_data = data
    review.save(update_fields=fields)
    return "REPAIRED", review.pk


def _members() -> list[StructuredPoolMember]:
    now = timezone.now()
    return [
        member
        for member in StructuredPoolMember.objects.filter(enabled=True, profile__is_active=True).select_related(
            "profile", "profile__service"
        )
        if member.profile.available
        and not service_cooling(member.profile.service_id)
        and (member.cooldown_until is None or member.cooldown_until <= now)
    ]


def _queue_reason(review: ReviewRecord, *, visual: bool, fallback: bool) -> str:
    data = _raw(review)
    if _marker(data).get("retry_batch_id"):
        return "ALREADY_QUEUED"
    text = build_analysis_text(title=review.title, content=review.content, record_type=review.record_type)
    usable_text = bool(text.strip()) and not is_legacy_attachment_placeholder(text, image_hint=True)
    if _image_hint(data):
        if (attachment_urls(data) and visual) or (usable_text and fallback):
            return "READY"
        return "WAITING_FOR_IMAGE_OR_VISION"
    return "READY" if usable_text else "NO_ANALYZABLE_INPUT"


@transaction.atomic
def _queue(ids: list[int], *, user_id: int, fallback: bool) -> tuple[list[int], list[int], dict[int, str]]:
    VoiceAutomationSetting.objects.get_or_create(pk=1)
    VoiceAutomationSetting.objects.select_for_update().get(pk=1)
    if active_batches().exists():
        raise HistoryRepairBusy("analysis queue is active")
    members = _members()
    if not members:
        return [], [], dict.fromkeys(ids, "NO_USABLE_MODEL")
    visual = any(member.profile.supports_vision for member in members)
    grouped: dict[tuple[int, int], list[ReviewRecord]] = defaultdict(list)
    reasons: dict[int, str] = {}
    for review in _protected(ReviewRecord.objects.filter(pk__in=ids)).select_for_update().order_by("pk"):
        reason = _queue_reason(review, visual=visual, fallback=fallback)
        reasons[review.pk] = reason
        if reason == "READY":
            grouped[(review.product_id, review.source_id)].append(review)
    batch_ids = []
    queued_ids = []
    for (product_id, source_id), reviews in grouped.items():
        content_ids = [review.pk for review in reviews]
        batch = AnalysisBatch.objects.create(
            created_by_id=user_id,
            product_id=product_id,
            source_id=source_id,
            corpus_version=RAW_HISTORY_REPAIR_VERSION,
            provider="MODEL_POOL",
            model_name="historical repair",
            prompt_version="structured_analysis_v1",
            requested_count=len(content_ids),
            dry_run=False,
            status=AnalysisBatchStatus.PENDING,
        )
        if not prepare_pool_batch(batch.pk, content_ids):
            raise HistoryRepairBusy("structured model pool unavailable")
        for review in reviews:
            data = dict(_raw(review))
            marker = _marker(data)
            marker.update(retry_batch_id=batch.pk, queued_at=timezone.now().isoformat())
            data[AUDIT_KEY] = marker
            review.raw_data = data
            review.save(update_fields=("raw_data", "updated_at"))
        batch_ids.append(batch.pk)
        queued_ids.extend(content_ids)
    return batch_ids, queued_ids, reasons


def _dispatch(batch_ids: list[int]) -> None:
    from apps.analysis.tasks import run_structured_pool_cycle

    for batch_id in batch_ids:
        try:
            run_structured_pool_cycle.delay(batch_id)
        except Exception:
            # Beat can recover these durable pending batches.
            logger.exception("history_repair_dispatch_failed batch_id=%s", batch_id)


def repair_honor_history(
    *,
    product_id: int | None = None,
    review_ids: list[int] | None = None,
    after_id: int = 0,
    limit: int = 100,
    scan_limit: int = 5000,
    apply: bool = False,
    refetch: bool = False,
    max_pages: int = 20,
    enqueue_user_id: int | None = None,
    allow_text_fallback: bool = False,
) -> dict[str, Any]:
    if not (1 <= limit <= 1000 and limit <= scan_limit <= 50000 and 1 <= max_pages <= 100 and after_id >= 0):
        raise ValueError("invalid repair bounds")
    if not apply and (refetch or enqueue_user_id is not None or allow_text_fallback):
        raise ValueError("refetch and enqueue require explicit apply")
    candidates, report = _scan(
        product_id=product_id, review_ids=review_ids or [], after_id=after_id, limit=limit, scan_limit=scan_limit
    )
    rows: list[dict[str, Any]] = [
        {
            "id": candidate.review.pk,
            "reasons": candidate.reasons,
            "local_text_repair": candidate.placeholder,
            "existing_image_references": len(attachment_urls(_raw(candidate.review))),
            "known_page": bool(_page_url(candidate.review)),
            "already_queued": bool(_marker(_raw(candidate.review)).get("retry_batch_id")),
        }
        for candidate in candidates
    ]
    report.update(dry_run=not apply, items=rows, repaired_ids=[], queued_ids=[], batch_ids=[], fetched_pages=0)
    if not apply or not candidates:
        return report
    source = DataSource.objects.get(code=SOURCE)
    token = uuid4()
    if not cache.add(ADMISSION_LOCK, str(token), timeout=600):
        raise HistoryRepairBusy("analysis admission is busy")
    acquired = False
    try:
        if active_batches().exists():
            raise HistoryRepairBusy("finish or cancel active analysis batches before repair")
        acquire_history_repair_lease(source.pk, token)
        acquired = True
        fetcher = ReferenceFetcher(source_id=source.pk, token=token, max_pages=max_pages) if refetch else None
        retry_ids = []
        for candidate, row in zip(candidates, rows, strict=True):
            if cache.get(ADMISSION_LOCK) != str(token):
                raise HistoryRepairBusy("analysis admission lock expired")
            cache.touch(ADMISSION_LOCK, timeout=600)
            renew_history_repair_lease(source.pk, token)
            fetched = None
            if fetcher is not None and candidate.refetch:
                fetched, row["refetch_result"] = fetcher.fetch(candidate.review)
            row["repair_result"], review_id = _apply(candidate, fetched)
            if review_id is not None:
                retry_ids.append(review_id)
                if row["repair_result"] == "REPAIRED":
                    report["repaired_ids"].append(review_id)
        if fetcher is not None:
            report.update(fetched_pages=len(fetcher.pages), fetch_stopped=fetcher.stopped)
        if enqueue_user_id is not None:
            batches, queued, reasons = _queue(retry_ids, user_id=enqueue_user_id, fallback=allow_text_fallback)
            report.update(batch_ids=batches, queued_ids=queued)
            for row in rows:
                row["queue_result"] = reasons.get(row["id"], "SKIPPED_CHANGED_OR_BUSY")
            _dispatch(batches)
        return report
    finally:
        if acquired:
            release_history_repair_lease(source.pk, token)
        if cache.get(ADMISSION_LOCK) == str(token):
            cache.delete(ADMISSION_LOCK)
