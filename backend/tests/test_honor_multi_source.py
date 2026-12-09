from __future__ import annotations

import pytest
from collectors.base import NormalizedReview
from collectors.honor_club.client import validate_honor_url
from collectors.honor_club.parser import extract_thread_page_count, parse_forum_page, parse_thread_page
from collectors.honor_club.product_identity import identify_product
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.collection.services.review_persistence import persist_review
from apps.products.models import Product
from apps.reviews.models import ReviewDiscovery
from apps.sources.models import DataSource, SourceTarget
from apps.sources.services.cleanup import CleanupBlocked, cleanup_preview, execute_cleanup

ALIASES = {1: ["荣耀 Power"], 2: ["荣耀 Power 2"]}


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
    for _ in range(2):
        result = persist_review(other, review)
        assert not result.inserted
        assert result.review.pk == canonical.pk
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
