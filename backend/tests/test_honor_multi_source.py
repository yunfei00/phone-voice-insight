from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from io import StringIO
from types import SimpleNamespace

import httpx
import pytest
from collectors.base import NormalizedReview
from collectors.honor_club.client import HonorClubClient, validate_honor_url
from collectors.honor_club.collector import HonorClubCollector
from collectors.honor_club.parser import extract_thread_page_count, parse_forum_page, parse_thread_page
from collectors.honor_club.product_identity import identify_product
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from rest_framework.test import APIClient

from apps.collection.models import CollectionDiscoveredThread, CollectionSourceLease
from apps.collection.serializers import CollectionTaskSerializer
from apps.collection.services.collection_runner import run_collection
from apps.collection.services.orchestration import create_collection_task, shared_collection_allowed
from apps.collection.services.review_persistence import persist_review
from apps.products.models import Product
from apps.reviews.models import PendingHonorReview, ReviewDiscovery, ReviewRecord
from apps.sources.models import DataSource, SourceTarget
from apps.sources.services.cleanup import CleanupBlocked, cleanup_preview, execute_cleanup

ALIASES = {1: ["荣耀 Power"], 2: ["荣耀 Power 2"]}


@pytest.mark.django_db
def test_pause_queue_resume_and_gate_backfill(source_target: SourceTarget, api_client: APIClient) -> None:
    task = create_collection_task(source_target=source_target, task_type="FULL")
    prefix = f"/api/v1/collection-tasks/{task.pk}"
    assert api_client.post(f"{prefix}/pause/").status_code == 202
    task.refresh_from_db()
    assert task.status == "PAUSED"
    from unittest.mock import patch

    with patch("apps.collection.views.enqueue_collection_task") as enqueue:
        assert api_client.post(f"{prefix}/resume/").status_code == 202
        enqueue.assert_called_once_with(task.pk, force=True)
    CollectionDiscoveredThread.objects.create(
        task=task,
        thread_id="120",
        topic_page=1,
        status="FAILED",
        thread_url="https://club.honor.com/cn/thread-120-1-1.html",
    )
    response = api_client.post("/api/v1/collection-tasks/historical-backfill/", {"history_task_id": task.pk})
    assert response.status_code == 403


@pytest.mark.django_db
@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=True)
def test_backfill_only_queues_failed_selected_threads(product: Product, api_client: APIClient) -> None:
    source = DataSource.objects.get(code="HONOR_CLUB")
    target = SourceTarget.objects.create(
        source=source,
        product=product,
        name="补采历史入口",
        target_type="TOPIC",
        target_url="https://club.honor.com/cn/threadtopic-595-1.html",
    )
    history = create_collection_task(source_target=target, task_type="FULL")
    history.status = "FAILED"
    history.save(update_fields=("status",))
    for tid, status in [("120", "FAILED"), ("121", "SUCCESS")]:
        CollectionDiscoveredThread.objects.create(
            task=history,
            thread_id=tid,
            topic_page=1,
            status=status,
            thread_url=f"https://club.honor.com/cn/thread-{tid}-1-1.html",
        )
    from unittest.mock import patch

    from apps.collection.models import CollectionTask

    with patch("apps.collection.views.enqueue_collection_task") as enqueue:
        response = api_client.post(
            "/api/v1/collection-tasks/historical-backfill/",
            {"history_task_id": history.pk, "scope": "failed"},
        )
        assert response.status_code == 201
        task = CollectionTask.objects.get(pk=response.data["id"])
        enqueue.assert_called_once_with(task.pk)
    assert task.last_checkpoint == {"phase": "collection", "historical_backfill": True}
    assert list(task.discovered_threads.values_list("thread_id", flat=True)) == ["120"]


@pytest.mark.parametrize(
    ("device", "text", "official", "selected", "status"),
    [
        ("来自\uff1a荣耀Power", "没有网络", False, 1, "MATCHED"),
        ("来自\uff1a荣耀Power2", "没有网络", False, 2, "MATCHED"),
        ("浏览器", "我的荣耀 Power 2 断流", False, 2, "MATCHED"),
        ("荣耀 Power2", "我的荣耀 Power 断流", False, None, "CONFLICT"),
        ("荣耀 Power2", "", True, None, "CONTEXT_ONLY"),
        ("荣耀 Magic900", "", False, None, "UNREGISTERED"),
        ("PC-VOC", "", False, None, "PENDING"),
    ],
)
def test_identity(device: str, text: str, official: bool, selected: int | None, status: str) -> None:
    result = identify_product(device=device, text=text, official=official, aliases=ALIASES)
    assert result.feedback_product_id == selected
    assert result.status == status


def test_forum_dom_excludes_sidebar_duplicates_and_external_links() -> None:
    html = """
    <div id="threadlisttableid" summary="forum_4508">
        <div id="stickthread_120">
            <a class="list-tit" href="thread-120-1-1.html?extra=page%3D1">置顶</a>
            <span class="thd_sort"><a href="forum-4508-11886-1.html?filter=lastpost">通信</a></span>
            <div class="forumlist-sinfo"><em>发表时间 <span title="2026-12-09 08:00">今天</span></em></div>
            <span class="thd-comment">2</span>
        </div>
        <div id="normalthread_120"><a class="list-tit" href="thread-120-1-1.html">重复</a></div>
        <div id="normalthread_121">
            <a class="list-tit" href="https://example.com/cn/thread-121-1-1.html">外链</a>
        </div>
    </div>
    <div id="normalthread_999"><a class="list-tit" href="thread-999-1-1.html">推荐</a></div>
    """
    (row,) = parse_forum_page(html, forum_id=4508)
    assert row.payload["thread_id"] == "120"
    assert row.payload["is_pinned"] is True
    assert row.payload["forum_category_id"] == "11886"
    assert row.payload["published_at_raw"] == "2026-12-09 08:00"
    assert row.payload["reply_count"] == "2"
    assert not parse_forum_page(html, forum_id=5268)


def test_desktop_device_fields_are_floor_specific() -> None:
    rows = parse_thread_page(
        """
        <h1 id="thread_subject">帖子标题</h1>
        <div id="post_100"><div class="authi"><em class="fmty">来自&#65306;荣耀Power</em></div>
        <div id="postmessage_100">帖子正文</div></div>
        <div id="post_101"><div class="authi"><em class="fmty">来自&#65306;荣耀Power2</em></div>
        <div id="postmessage_101">回复正文</div></div>
        """,
        thread_id="120",
        thread_url="https://club.honor.com/cn/thread-120-1-1.html",
        listing_data={},
    )
    assert [row.payload["raw_data"]["device_source"] for row in rows] == [
        "来自\uff1a荣耀Power",
        "来自\uff1a荣耀Power2",
    ]


def test_reply_page_count_ignores_unrelated_and_untrusted_links() -> None:
    html = """
        <a href="thread-120-2-1.html?extra=page%3D1">下一页</a>
        <a href="/cn/thread-120-12-1.html">末页</a>
        <a href="/cn/thread-120-42-2.html">非标准页</a>
        <a href="/cn/thread-121-900-1.html">推荐帖子</a>
        <a href="https://example.com/cn/thread-120-999-1.html">不可信链接</a>
        <a href="/cn/other.html?next=thread-120-888-1.html">非分页链接</a>
    """
    assert extract_thread_page_count(html, thread_id="120") == 12


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("forum-5268-2.html?filter=dateline", True),
        ("forum-4508-2.html?filter=lastpost", True),
        ("forum-4508-2.html?filter=lastpost&page=4", False),
        ("forum-4508-11886-1.html?filter=lastpost", False),
        ("thread-120-1-1.html?filter=lastpost", False),
    ],
)
def test_forum_url_allowlist(path: str, allowed: bool) -> None:
    assert validate_honor_url(f"https://club.honor.com/cn/{path}")[0] is allowed


@pytest.mark.django_db
@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=False)
def test_authorization_applies_even_to_forum_url_on_legacy_target(product: Product) -> None:
    source = DataSource.objects.get(code="HONOR_CLUB")
    target = SourceTarget(
        source=source,
        product=product,
        target_type="COMMUNITY",
        target_url="https://club.honor.com/cn/forum-5268-1.html",
    )
    assert not shared_collection_allowed(target)


@pytest.mark.django_db
def test_discovery_preserves_owner_and_blocks_unsafe_cleanup(
    product: Product, source: DataSource, source_target: SourceTarget, api_client: APIClient
) -> None:
    assert api_client is not None
    other_product = Product.objects.create(brand=product.brand, name="另一手机", normalized_name="OTHERPHONE")
    other = SourceTarget.objects.create(source=source, product=other_product, name="第二入口", target_type="COMMUNITY")
    review = NormalizedReview(
        external_id="thread:123", parent_external_id=None, record_type="THREAD", title="主题", content="正文"
    )
    canonical = persist_review(source_target, review).review
    assert canonical is not None
    for _ in range(2):
        result = persist_review(other, review)
        assert not result.inserted
        assert result.review is not None and result.review.pk == canonical.pk
    canonical.refresh_from_db()
    assert canonical.product_id == product.pk
    assert canonical.source_target_id == source_target.pk
    assert ReviewDiscovery.objects.filter(review=canonical, source_target=other).count() == 1
    visible = api_client.get("/api/v1/reviews/", {"source_target": other.pk})
    assert visible.status_code == 200
    assert [record["id"] for record in visible.data["results"]] == [canonical.pk]
    preview = cleanup_preview(source_target)
    assert preview["thread_count"] == 0
    assert preview["shared_record_count"] == 1
    operator = get_user_model().objects.get(username="test-admin")
    with pytest.raises(CleanupBlocked, match="共享反馈"):
        execute_cleanup(source_target.pk, operator)
    execute_cleanup(other.pk, operator)
    canonical.refresh_from_db()
    assert not ReviewDiscovery.objects.filter(review=canonical).exists()


@pytest.mark.django_db
@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=True)
@pytest.mark.parametrize("pages", [1, 2345])
def test_mock_forum_three_pages_resume_and_rematch(
    product: Product, monkeypatch: pytest.MonkeyPatch, pages: int
) -> None:
    monkeypatch.setattr(
        "apps.collection.services.honor_full.shutil.disk_usage",
        lambda _: SimpleNamespace(free=20 * 1024**3, used=40 * 1024**3, total=60 * 1024**3),
    )
    source = DataSource.objects.get(code="HONOR_CLUB")
    power, _ = Product.objects.get_or_create(
        normalized_name="HONOR_POWER",
        defaults={"name": "荣耀 Power", "brand": product.brand},
    )
    target = SourceTarget.objects.create(
        source=source,
        name="模拟共享版块",
        target_type="PRODUCT_FORUM",
        target_url="https://club.honor.com/cn/forum-5268-1.html?filter=dateline",
        config_json={"full_chunk_topic_pages": 1, "full_chunk_reply_pages": 1, "min_free_gib": 1},
    )
    requests: Counter[str] = Counter()

    def serve(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests[path] += 1
        if "forum-" in path:
            html = f"""
            <div id="fd_page_top"><a href="forum-5268-{pages}.html?filter=dateline">{pages}</a></div>
            <div id="threadlisttableid" summary="forum_5268">
            <div id="normalthread_120"><a class="list-tit" href="thread-120-1-1.html">反馈</a></div></div>
            """
        else:
            page = int(path.split("-")[2])
            reply_model = "荣耀Power2" if page != 3 else "荣耀测试新型号"
            op = (
                '<div id="post_90"><div class="authi"><em class="fmty">荣耀Power</em></div>'
                '<div id="postmessage_90">信号差</div></div>'
                if page == 1
                else ""
            )
            html = f"""
            <h1 id="thread_subject">反馈</h1>{op}
            <a href="thread-120-3-1.html">3</a>
            <div id="post_{90 + page}"><div class="authi"><em class="fmty">{reply_model}</em></div>
            <div id="postmessage_{90 + page}">导航定位漂移</div></div>
            """
        return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

    def fresh_collector(_: str) -> HonorClubCollector:
        return HonorClubCollector(HonorClubClient(transport=httpx.MockTransport(serve), sleeper=lambda _: None))

    monkeypatch.setattr("apps.collection.services.collection_runner.get_collector", fresh_collector)
    task = create_collection_task(source_target=target, task_type="FULL")
    first = run_collection(task.pk)
    assert first.continuation_required
    task.refresh_from_db()
    if pages > 1:
        assert task.last_checkpoint["expected_topic_pages"] == pages
        assert task.last_checkpoint["next_topic_page"] == 2
        assert sum(requests.values()) == 1
        return
    assert task.discovered_threads.get().next_reply_page == 2
    progress = CollectionTaskSerializer(task).data["progress"]
    assert progress["percentage"] == 30
    assert progress["total_threads"] == 1
    assert progress["processed_threads"] == 0
    monkeypatch.setattr(
        "apps.collection.services.honor_full.shutil.disk_usage",
        lambda _: SimpleNamespace(free=0, used=60 * 1024**3, total=60 * 1024**3),
    )
    run_collection(task.pk)
    task.refresh_from_db()
    assert task.status == "PAUSED"
    assert task.waiting_reason.startswith("DISK_GUARD")
    assert task.discovered_threads.get().next_reply_page == 2
    assert not CollectionSourceLease.objects.filter(owner_task=task).exists()
    monkeypatch.setattr(
        "apps.collection.services.honor_full.shutil.disk_usage",
        lambda _: SimpleNamespace(free=20 * 1024**3, used=40 * 1024**3, total=60 * 1024**3),
    )
    task.transition_to("PENDING")
    task.save(update_fields=("status",))
    for _ in range(4):
        result = run_collection(task.pk)
        if not result.continuation_required:
            break
    assert result.completion_verified
    assert task.discovered_threads.get().reply_pages_scanned == 3
    assert sum(requests.values()) == 4
    assert ReviewRecord.objects.get(external_id="thread:120").product_id == power.pk
    assert ReviewRecord.objects.get(external_id="honor_post:91").product_id == product.pk
    assert ReviewRecord.objects.filter(source_target=target).count() == 4
    assert not PendingHonorReview.objects.filter(source_target=target).exists()
    new_model = Product.objects.get(normalized_name="荣耀测试新型号")
    assert ReviewRecord.objects.get(external_id="honor_post:93").product_id == new_model.pk


@pytest.mark.django_db
@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=True)
def test_complete_old_thread_skips_network_but_new_reply_is_collected(
    product: Product, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "apps.collection.services.honor_full.shutil.disk_usage",
        lambda _: SimpleNamespace(free=20 * 1024**3, used=40 * 1024**3, total=60 * 1024**3),
    )
    source = DataSource.objects.get(code="HONOR_CLUB")
    first = SourceTarget.objects.create(
        source=source,
        name="产品版块",
        target_type="PRODUCT_FORUM",
        target_url="https://club.honor.com/cn/forum-5268-1.html?filter=dateline",
    )
    second = SourceTarget.objects.create(
        source=source,
        name="反馈版块",
        target_type="FEEDBACK_FORUM",
        target_url="https://club.honor.com/cn/forum-4508-1.html?filter=dateline",
    )
    replies = 1
    requests: Counter[str] = Counter()

    def serve(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests[path] += 1
        if "forum-" in path:
            forum_id = path.split("-")[1]
            html = f"""
            <div id="fd_page_top"><a href="forum-{forum_id}-1.html?filter=dateline">1</a></div>
            <div id="threadlisttableid" summary="forum_{forum_id}">
            <div id="normalthread_901"><a class="list-tit" href="thread-901-1-1.html">反馈</a>
            <span class="thd-comment">{replies}</span></div></div>
            """
        else:
            html = """
            <h1 id="thread_subject">反馈</h1>
            <div id="post_100"><div class="authi"><em class="fmty">荣耀Power2</em></div>
            <div id="postmessage_100">信号差</div></div>
            """
            for index in range(replies):
                html += f"""
                <div id="post_{101 + index}"><div class="authi"><em class="fmty">荣耀Power2</em></div>
                <div id="postmessage_{101 + index}">回复内容 {index}</div></div>
                """
        return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

    def fresh_collector(_: str) -> HonorClubCollector:
        return HonorClubCollector(HonorClubClient(transport=httpx.MockTransport(serve), sleeper=lambda _: None))

    monkeypatch.setattr("apps.collection.services.collection_runner.get_collector", fresh_collector)
    thread_path = "/cn/thread-901-1-1.html"
    initial = create_collection_task(source_target=first, task_type="FULL")
    assert run_collection(initial.pk).completion_verified
    assert requests[thread_path] == 1
    assert ReviewRecord.objects.filter(source_target=first).count() == 2
    prior = initial.discovered_threads.get()
    assert prior.status == "SUCCESS"
    assert prior.source_reported_reply_count == 1
    assert prior.collected_reply_count == 1
    assert prior.expected_reply_pages == 1
    assert prior.next_reply_page == 2

    repeated = create_collection_task(source_target=second, task_type="FULL")
    assert run_collection(repeated.pk).completion_verified
    repeated.refresh_from_db()
    assert requests[thread_path] == 1
    assert repeated.verification_report["fast_skipped_threads"] == 1
    assert repeated.new_records == 0
    assert repeated.new_threads == 0
    assert repeated.known_threads == 1
    assert repeated.discovered_threads.get().collected_reply_count == 1
    assert ReviewDiscovery.objects.filter(source_target=second).count() == 2
    progress = CollectionTaskSerializer(repeated).data["progress"]
    assert progress["percentage"] == 100
    assert progress["processed_threads"] == 1
    assert progress["reused_threads"] == 1

    replies = 2
    changed = create_collection_task(source_target=second, task_type="FULL")
    assert run_collection(changed.pk).completion_verified
    changed.refresh_from_db()
    assert requests[thread_path] == 2
    assert changed.verification_report["fast_skipped_threads"] == 0
    assert changed.new_records == 1
    assert changed.new_threads == 0
    assert changed.known_threads == 1
    assert ReviewRecord.objects.filter(source=source, external_id="honor_post:102").exists()
    assert ReviewRecord.objects.get(source=source, external_id="thread:901").product_id == product.pk


@pytest.mark.django_db
@pytest.mark.parametrize(
    "restricted_html",
    [
        '<title>提示信息</title><div id="messagetext">登录后无访问权限</div>',
        "<title>登录荣耀俱乐部</title>",
    ],
)
@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=True)
def test_restricted_shared_thread_does_not_stop_remaining_collection(
    restricted_html: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "apps.collection.services.honor_full.shutil.disk_usage",
        lambda _: SimpleNamespace(free=20 * 1024**3, used=40 * 1024**3, total=60 * 1024**3),
    )
    source = DataSource.objects.get(code="HONOR_CLUB")
    target = SourceTarget.objects.create(
        source=source,
        name="受限帖子跳过测试",
        target_type="PRODUCT_FORUM",
        target_url="https://club.honor.com/cn/forum-5268-1.html?filter=dateline",
    )
    requests: Counter[str] = Counter()

    def serve(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests[path] += 1
        if "forum-" in path:
            html = """
            <div id="fd_page_top"><a href="forum-5268-1.html?filter=dateline">1</a></div>
            <div id="threadlisttableid" summary="forum_5268">
            <div id="normalthread_903"><a class="list-tit" href="thread-903-1-1.html">受限帖子</a>
            <span class="thd-comment">0</span></div>
            <div id="normalthread_904"><a class="list-tit" href="thread-904-1-1.html">正常帖子</a>
            <span class="thd-comment">0</span></div></div>
            """
        elif "thread-903-" in path:
            html = restricted_html
        else:
            html = """
            <h1 id="thread_subject">荣耀Power2反馈</h1>
            <div id="post_300"><div class="authi"><em class="fmty">荣耀Power2</em></div>
            <div id="postmessage_300">信号差</div></div>
            """
        return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

    def fresh_collector(_: str) -> HonorClubCollector:
        return HonorClubCollector(HonorClubClient(transport=httpx.MockTransport(serve), sleeper=lambda _: None))

    monkeypatch.setattr("apps.collection.services.collection_runner.get_collector", fresh_collector)
    task = create_collection_task(source_target=target, task_type="FULL")
    assert run_collection(task.pk).completion_verified
    task.refresh_from_db()
    assert task.status == "SUCCESS"
    assert task.failure_count == 0
    assert requests["/cn/thread-903-1-1.html"] == 1
    assert requests["/cn/thread-904-1-1.html"] == 1
    assert task.discovered_threads.get(thread_id="903").status == "BLOCKED_SKIPPED"
    assert task.discovered_threads.get(thread_id="904").status == "SUCCESS"
    report = task.verification_report
    assert report["accessible_scope_verified"]
    assert not report["all_discovered_threads_accessible"]
    assert report["access_blocked_skipped_threads"] == 1
    assert report["access_blocked_thread_details"][0]["thread_url"].endswith("thread-903-1-1.html")
    assert report["access_blocked_thread_details"][0]["attempts"] == 1
    assert report["access_blocked_thread_details"][0]["last_error"]
    progress = CollectionTaskSerializer(task).data["progress"]
    assert progress["percentage"] == 100
    assert progress["blocked_threads"] == 1


@pytest.mark.django_db
@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=True)
def test_shared_complete_thread_with_pending_identity_reuses_saved_content(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apps.collection.services.honor_full.shutil.disk_usage",
        lambda _: SimpleNamespace(free=20 * 1024**3, used=40 * 1024**3, total=60 * 1024**3),
    )
    source = DataSource.objects.get(code="HONOR_CLUB")
    target = SourceTarget.objects.create(
        source=source,
        name="未知机型复用测试",
        target_type="PRODUCT_FORUM",
        target_url="https://club.honor.com/cn/forum-5268-1.html?filter=dateline",
    )
    requests: Counter[str] = Counter()

    def serve(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests[path] += 1
        if "forum-" in path:
            html = """
            <div id="fd_page_top"><a href="forum-5268-1.html?filter=dateline">1</a></div>
            <div id="threadlisttableid" summary="forum_5268">
            <div id="normalthread_902"><a class="list-tit" href="thread-902-1-1.html">反馈</a>
            <span class="thd-comment">1</span></div></div>
            """
        else:
            html = """
            <h1 id="thread_subject">反馈</h1>
            <div id="post_200"><div id="postmessage_200">信号差</div></div>
            <div id="post_201"><div id="postmessage_201">回复内容</div></div>
            """
        return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

    def fresh_collector(_: str) -> HonorClubCollector:
        return HonorClubCollector(HonorClubClient(transport=httpx.MockTransport(serve), sleeper=lambda _: None))

    monkeypatch.setattr("apps.collection.services.collection_runner.get_collector", fresh_collector)
    thread_path = "/cn/thread-902-1-1.html"
    initial = create_collection_task(source_target=target, task_type="FULL")
    assert run_collection(initial.pk).completion_verified
    assert PendingHonorReview.objects.filter(source_target=target).count() == 2
    assert requests[thread_path] == 1
    repeated = create_collection_task(source_target=target, task_type="FULL")
    assert run_collection(repeated.pk).completion_verified
    repeated.refresh_from_db()
    assert requests[thread_path] == 1
    assert repeated.verification_report["fast_skipped_threads"] == 1
    assert repeated.known_threads == 1
    assert PendingHonorReview.objects.filter(source_target=target).count() == 2

    PendingHonorReview.objects.filter(source_target=target, payload__record_type="REPLY").delete()
    repaired = create_collection_task(source_target=target, task_type="FULL")
    assert run_collection(repaired.pk).completion_verified
    assert requests[thread_path] == 2
    assert PendingHonorReview.objects.filter(source_target=target).count() == 2


@pytest.mark.django_db
def test_device_badge_priority_and_offline_batch_rematch(product: Product) -> None:
    source = DataSource.objects.get(code="HONOR_CLUB")
    power, _ = Product.objects.get_or_create(
        normalized_name="HONOR_POWER",
        defaults={"name": "荣耀 Power", "brand": product.brand},
    )
    target = SourceTarget.objects.create(
        source=source,
        name="设备徽章批量归属",
        target_type="PRODUCT_FORUM",
        target_url="https://club.honor.com/cn/forum-5268-1.html?filter=dateline",
    )
    examples = [
        ("thread:801", "来自\uff1a荣耀Power2", "我的荣耀 Power 无网络", False),
        ("honor_post:802", "HONOR Power 2", "官方回复", True),
        ("honor_post:803", "荣耀 Magic900", "导航定位慢", False),
        ("honor_post:804", "HONOR Magic 900", "感谢反馈", False),
        ("honor_post:805", "浏览器", "没有设备信息", False),
        ("honor_post:806", "PC-VOC", "没有设备信息", False),
    ]
    for external_id, device, content, official in examples:
        review = NormalizedReview(
            external_id=external_id,
            parent_external_id=None if external_id.startswith("thread:") else "thread:801",
            record_type="THREAD" if external_id.startswith("thread:") else "OFFICIAL_REPLY" if official else "REPLY",
            title="",
            content=content,
            is_official=official,
            raw_data={"device_source": device},
        )
        PendingHonorReview.objects.create(
            source=source,
            source_target=target,
            external_id=external_id,
            identity_status="PENDING",
            payload=asdict(review),
        )

    call_command("rematch_honor_reviews", "--all", "--dry-run", "--limit", "2", stdout=StringIO())
    assert PendingHonorReview.objects.filter(source_target=target).count() == 6
    assert not ReviewRecord.objects.filter(source_target=target).exists()
    assert not Product.objects.filter(normalized_name="荣耀magic900").exists()

    call_command("rematch_honor_reviews", "--all", "--limit", "2", stdout=StringIO())
    assert ReviewRecord.objects.filter(source_target=target).count() == 4
    assert PendingHonorReview.objects.filter(source_target=target).count() == 2
    main = ReviewRecord.objects.get(source=source, external_id="thread:801")
    assert main.product_id == product.pk
    assert main.raw_data["product_identity"]["evidence"] == "device_priority"
    assert power.pk in main.raw_data["product_identity"]["candidate_ids"]
    official_reply = ReviewRecord.objects.get(source=source, external_id="honor_post:802")
    assert official_reply.is_official and official_reply.product_id == product.pk
    model = Product.objects.get(normalized_name="荣耀magic900")
    assert ReviewRecord.objects.filter(source_target=target, product=model).count() == 2
    assert set(PendingHonorReview.objects.filter(source_target=target).values_list("external_id", flat=True)) == {
        "honor_post:805",
        "honor_post:806",
    }
    call_command("rematch_honor_reviews", "--all", stdout=StringIO())
    assert ReviewRecord.objects.filter(source_target=target).count() == 4


@pytest.mark.django_db
def test_desktop_shared_fmty_device_reaches_formal_review(product: Product) -> None:
    source = DataSource.objects.get(code="HONOR_CLUB")
    target = SourceTarget.objects.create(
        source=source,
        name="双徽章正式入库",
        target_type="PRODUCT_FORUM",
        target_url="https://club.honor.com/cn/forum-5268-1.html?filter=dateline",
    )
    rows = parse_thread_page(
        """
        <h1 id="thread_subject">信号反馈</h1>
        <div id="post_100"><div class="authi">
          <span class="fmty">福建</span><span class="fmty">来自&#65306;Power 2</span>
        </div><div id="postmessage_100">信号差</div></div>
        <div id="post_101"><div class="authi"><span class="fmty">广东</span></div>
          <div id="postmessage_101">没有机型信息</div></div>
        """,
        thread_id="100",
        thread_url="https://club.honor.com/cn/thread-100-1-1.html",
        listing_data={},
    )
    collector = HonorClubCollector()
    result = persist_review(target, collector.normalize_record(rows[0]))
    assert result.review is not None
    assert result.review.product_id == product.pk
    assert result.review.raw_data["product_identity"]["device_product_id"] == product.pk
    assert result.review.raw_data["device_source"] == "来自\uff1aPower 2"
    assert persist_review(target, collector.normalize_record(rows[1])).review is None
    assert PendingHonorReview.objects.filter(source_target=target, external_id="honor_post:101").exists()


@pytest.mark.django_db
def test_honor_attachment_metadata_persists_and_existing_body_is_not_rewritten(product: Product) -> None:
    source = DataSource.objects.get(code="HONOR_CLUB")
    target = SourceTarget.objects.create(
        source=source,
        product=product,
        name="附件回归",
        target_type="TOPIC",
        target_url="https://club.honor.com/cn/threadtopic-595-1.html",
    )
    # A previous collection stored the attachment text as the body.
    old = persist_review(
        target,
        NormalizedReview(
            external_id="thread:100",
            parent_external_id=None,
            record_type="THREAD",
            title="荣耀Power2信号异常",
            content="IMG_001.jpg (1 MB, 下载次数: 0)",
        ),
    ).review
    assert old is not None
    old_body = old.content
    old_hash = old.content_hash

    html = """
    <div class="hbtTbox"><h1>荣耀Power2信号异常</h1></div>
    <div class="wapFirstThread"><div class="imagebox">
      <img src="/images/IMG_001.jpg"><span>IMG_001.jpg (1 MB, 下载次数: 0)</span>
    </div></div>
    <div class="hbt-pl" id="pid102">
      <div class="viewContPl"><div class="imagebox"><img src="/images/reply.jpg"></div></div>
    </div>
    """
    collector = HonorClubCollector()
    rows = parse_thread_page(
        html, thread_id="100", thread_url="https://club.honor.com/cn/thread-100-1-1.html", listing_data={}
    )
    old_result = persist_review(target, collector.normalize_record(rows[0]))
    assert not old_result.inserted
    old.refresh_from_db()
    assert old.content == old_body
    assert old.content_hash == old_hash
    assert old.raw_data["image_attachments"] == [{"url": "https://club.honor.com/images/IMG_001.jpg"}]

    reply_result = persist_review(target, collector.normalize_record(rows[1]))
    assert reply_result.inserted
    assert reply_result.review is not None
    assert reply_result.review.content == ""
    assert reply_result.review.raw_data["has_image"] is True
    assert reply_result.review.raw_data["has_analyzable_text"] is False
    assert not persist_review(target, collector.normalize_record(rows[1])).inserted

    main = parse_thread_page(
        html.split('<div class="hbt-pl"')[0],
        thread_id="200",
        thread_url="https://club.honor.com/cn/thread-200-1-1.html",
        listing_data={},
    )[0]
    inserted = persist_review(target, collector.normalize_record(main))
    assert inserted.inserted
    assert inserted.review is not None
    assert inserted.review.content == "荣耀Power2信号异常"
    assert inserted.review.raw_data["parsed_text_source"] == "title"
    assert ReviewRecord.objects.filter(source_target=target).count() == 3


@pytest.mark.django_db
@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=True)
@pytest.mark.parametrize("blocked", ["thread", "page", "first", "rate", "consecutive"])
def test_shared_access_cooldown(blocked: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from django.utils import timezone

    from apps.collection.tasks import enqueue_collection_task, reconcile_collection_tasks

    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(
        "apps.collection.services.honor_full.shutil.disk_usage",
        lambda _: SimpleNamespace(free=20 * 1024**3, used=40 * 1024**3, total=60 * 1024**3),
    )
    target = SourceTarget.objects.create(
        source=DataSource.objects.get(code="HONOR_CLUB"),
        name="冷却测试",
        target_type="PRODUCT_FORUM",
        target_url="https://club.honor.com/cn/forum-5268-1.html?filter=dateline",
    )
    hits: Counter[str] = Counter()
    restricted = True

    def serve(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        hits[path] += 1
        headers = {"Content-Type": "text/html"}
        if restricted and (
            (blocked == "first" and "forum-5268-1." in path)
            or (blocked == "page" and "forum-5268-2." in path)
            or (blocked in {"thread", "rate"} and "thread-902-" in path)
            or (blocked == "consecutive" and "thread-" in path)
        ):
            if blocked == "rate":
                headers["Retry-After"] = "7200"
            return httpx.Response(429 if blocked == "rate" else 200, text="请输入验证码", headers=headers)
        if "forum-" in path:
            tid = 900 + int(path.split("-")[2].split(".")[0])
            html = f"""
            <div id="fd_page_top"><a href="forum-5268-3.html?filter=dateline">3</a></div>
            <div id="threadlisttableid" summary="forum_5268">
            <div id="normalthread_{tid}"><a class="list-tit" href="thread-{tid}-1-1.html">测试</a>
            <span class="thd-comment">0</span></div></div>"""
        else:
            tid = int(path.split("-")[1])
            html = f"""<h1 id="thread_subject">荣耀Power2反馈</h1>
            <div id="post_{tid}"><div class="authi"><em class="fmty">荣耀Power2</em></div>
            <div id="postmessage_{tid}">信号差</div></div>"""
        return httpx.Response(200, text=html, headers=headers)

    def fresh_collector(_: str) -> HonorClubCollector:
        return HonorClubCollector(HonorClubClient(transport=httpx.MockTransport(serve), sleeper=lambda _: None))

    monkeypatch.setattr("apps.collection.services.collection_runner.get_collector", fresh_collector)
    task = create_collection_task(source_target=target, task_type="FULL")
    for hours in [1, 2, 4, 8, 8] if blocked == "thread" else [1]:
        assert run_collection(task.pk).continuation_required
        task.refresh_from_db()
        assert task.status == "PENDING"
        assert task.resume_at == now + timedelta(hours=2 if blocked == "rate" else hours)
        assert not task.completion_verified
        assert not CollectionSourceLease.objects.filter(owner_task=task).exists()
        assert enqueue_collection_task(task.pk, force=True) is None
        assert reconcile_collection_tasks.run()["dispatched"] == 0
        if blocked in {"thread", "page"}:
            assert hits["/cn/thread-903-1-1.html"] == 1
        else:
            assert not hits["/cn/thread-903-1-1.html"]
        now = task.resume_at
    restricted = False
    monkeypatch.setattr("apps.collection.tasks.run_collection_task.apply_async", lambda **_kwargs: object())
    assert reconcile_collection_tasks.run()["dispatched"] == 1
    task.refresh_from_db()
    assert task.dispatch_token
    assert run_collection(task.pk, dispatch_token=task.dispatch_token).completion_verified
    task.refresh_from_db()
    assert task.resume_at is None
    assert task.discovered_threads.filter(status="SUCCESS").count() == 3
    assert hits["/cn/thread-903-1-1.html"] == 1
    assert task.last_checkpoint["last_recovery"]["hours"] == hours
    target.refresh_from_db()
    assert target.collection_state.recovery_hours == hours
    if blocked == "thread":
        restricted = True
        target.config_json = {"refresh_existing_threads": True}
        target.save()
        later = create_collection_task(source_target=target, task_type="INCREMENTAL")
        assert run_collection(later.pk).continuation_required
        later.refresh_from_db()
        assert later.resume_at == now + timedelta(hours=8)
