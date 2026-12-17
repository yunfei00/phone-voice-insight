import gzip
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from collectors.base import (
    CollectionCheckpoint,
    CollectionRequest,
    CollectorError,
    CollectorTarget,
)
from collectors.honor_club import HonorClubCollector
from collectors.honor_club.client import DEFAULT_USER_AGENT, HonorClubClient
from collectors.honor_club.date_parser import parse_honor_datetime
from collectors.honor_club.normalizer import build_fallback_external_id
from collectors.honor_club.parser import (
    extract_topic_identity,
    extract_topic_page_count,
    parse_thread_page,
    parse_topic_page,
)
from collectors.honor_club.role_mapper import map_author_role

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_topic_identity_falls_back_to_public_share_metadata() -> None:
    assert extract_topic_identity("<script>wxtitle = '#荣耀Power2#';</script>") == "#荣耀Power2#"


def test_topic_page_extracts_stable_threads_and_pagination() -> None:
    html = fixture("topic_page.html")
    records = parse_topic_page(html, topic_id=595)

    assert [record.payload["thread_id"] for record in records] == ["10001", "10002"]
    assert records[0].payload["thread_url"] == "https://club.honor.com/cn/thread-10001-1-1.html"
    assert records[0].payload["title"] == "荣耀Power2 续航体验"
    assert extract_topic_page_count(html, topic_id=595) == 2


def test_thread_page_extracts_thread_reply_time_and_device() -> None:
    records = parse_thread_page(
        fixture("thread_page.html"),
        thread_id="10001",
        thread_url="https://club.honor.com/cn/thread-10001-1-1.html",
        listing_data={
            "title": "荣耀Power2 续航体验",
            "topic_tags": ["#荣耀Power2#"],
            "latest_reply_time": "2026-08-10 12:30",
        },
    )

    assert [record.record_type for record in records] == ["THREAD", "REPLY"]
    assert "真实楼主正文" in records[0].payload["content"]
    assert records[0].payload["raw_data"]["device_source"] == "荣耀Power2"
    assert records[0].payload["raw_data"]["latest_reply_time"] == "2026-08-10 12:30"
    assert records[1].external_id == "honor_post:20001"
    assert records[1].payload["parent_external_id"] == "thread:10001"
    assert records[1].payload["published_at"].year == 2026


def test_image_only_thread_does_not_use_topic_metadata_as_content() -> None:
    html = """
    <div class="hbtTbox"><h1>Image showcase</h1></div>
    <div class="hbt-artc wapFirstThread">
      <div class="imagebox"><img src="example.jpg"></div>
      <div class="protalTag"><a class="protalTag2">HONOR Power2</a></div>
      <div><p class="ordinary_eye_num">9567 views</p></div>
      <p class="ordinary_last_text"></p>
    </div>
    """

    records = parse_thread_page(
        html,
        thread_id="10005",
        thread_url="https://club.honor.com/cn/thread-10005-1-1.html",
        listing_data={"topic_tags": ["HONOR Power2"]},
    )

    assert records[0].payload["content"] == "Image showcase"
    assert records[0].payload["raw_data"]["image_count"] == 1


def test_official_replies_are_normalized_as_official() -> None:
    collector = HonorClubCollector()
    records = parse_thread_page(
        fixture("thread_with_official_reply.html"),
        thread_id="10003",
        thread_url="https://club.honor.com/cn/thread-10003-1-1.html",
        listing_data={"topic_tags": ["#荣耀Power2#"]},
    )
    normalized = [collector.normalize_record(record) for record in records[1:]]

    assert {record.record_type for record in normalized} == {"OFFICIAL_REPLY"}
    assert all(record.author_role == "OFFICIAL" and record.is_official for record in normalized)
    assert "示例昵称" not in normalized[0].content
    assert normalized[0].content == "建议先检查系统更新。"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("荣耀答答团", "OFFICIAL"),
        ("荣耀俱乐部团队", "OFFICIAL"),
        ("版主", "MODERATOR"),
        ("实习版主", "MODERATOR"),
        ("玩机达人", "EXPERT"),
        ("摄影达人", "EXPERT"),
        ("LV10", "USER"),
        ("未标注", "UNKNOWN"),
    ],
)
def test_role_mapping(text: str, expected: str) -> None:
    assert map_author_role(text) == expected


def test_nested_comment_keeps_post_parent_and_cross_year_time() -> None:
    records = parse_thread_page(
        fixture("thread_with_nested_comment.html"),
        thread_id="10004",
        thread_url="https://club.honor.com/cn/thread-10004-1-1.html",
        listing_data={"topic_tags": ["#荣耀Power2#"]},
    )
    nested = records[-1]

    assert nested.external_id == "honor_comment:31001"
    assert nested.payload["parent_external_id"] == "honor_post:22001"
    assert nested.payload["published_at"].year == 2026
    assert nested.payload["raw_data"]["parent_resolution"] == "post"


def test_invalid_target_is_rejected_without_network() -> None:
    collector = HonorClubCollector()
    for url in (
        "https://example.com/cn/threadtopic-595-1.html",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://localhost/cn/thread-1-1-1.html",
        "https://127.0.0.1/cn/thread-1-1-1.html",
        "https://club.honor.com:not-a-port/cn/thread-1-1-1.html",
        "https://club.honor.com/cn/thread-1-1-1.html?redirect=https://example.com",
    ):
        result = collector.validate_target(
            CollectorTarget(source_code="HONOR_CLUB", product_code="HONOR_POWER2", target_url=url)
        )
        assert not result.is_valid


def test_unparseable_partial_date_returns_none_without_reference() -> None:
    assert parse_honor_datetime("1-19 19:14:30") is None
    assert parse_honor_datetime("not-a-date") is None


def test_desktop_user_agent_preserves_request_interval() -> None:
    user_agents: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        user_agents.append(request.headers["User-Agent"])
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html></html>")

    client = HonorClubClient(
        transport=httpx.MockTransport(handler),
        clock=lambda: 0.0,
        sleeper=sleeps.append,
    )
    url = "https://club.honor.com/cn/threadtopic-595-1.html"
    client.get_html(url, request_interval_seconds=1)
    client.get_html(url, request_interval_seconds=1)
    client.get_html(url, request_interval_seconds=5)
    assert user_agents == [DEFAULT_USER_AGENT] * 3
    assert DEFAULT_USER_AGENT.startswith("Mozilla/5.0")
    assert "Chrome/" in DEFAULT_USER_AGENT
    assert sleeps == [3.0, 5.0]


def test_known_mobile_redirect_is_followed_and_canonicalized() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if len(requested_urls) == 1:
            return httpx.Response(
                302,
                headers={"location": "cn/thread-30295048-1-1.html?mobile=2"},
                request=request,
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html>ok</html>",
            request=request,
        )

    client = HonorClubClient(transport=httpx.MockTransport(handler))
    response = client.get_html(
        "https://club.honor.com/cn/thread-30295048-1-1.html",
        request_interval_seconds=3,
    )

    assert requested_urls == [
        "https://club.honor.com/cn/thread-30295048-1-1.html",
        "https://club.honor.com/cn/thread-30295048-1-1.html?mobile=2",
    ]
    assert response.url == "https://club.honor.com/cn/thread-30295048-1-1.html"


def test_external_redirect_is_rejected_before_following() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://example.com/blocked"}, request=request)

    client = HonorClubClient(transport=httpx.MockTransport(handler))
    with pytest.raises(CollectorError, match="异常跳转"):
        client.get_html(
            "https://club.honor.com/cn/thread-30295048-1-1.html",
            request_interval_seconds=3,
        )
    assert requested_urls == ["https://club.honor.com/cn/thread-30295048-1-1.html"]


def test_compressed_response_is_decoded_once() -> None:
    html = "<html><body>荣耀 Power2</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8", "content-encoding": "gzip"},
            content=gzip.compress(html.encode()),
            request=request,
        )

    response = HonorClubClient(transport=httpx.MockTransport(handler)).get_html(
        "https://club.honor.com/cn/threadtopic-595-1.html",
        request_interval_seconds=3,
    )
    assert response.text == html


@pytest.mark.skipif(os.getenv("RUN_HONOR_LIVE_TESTS") != "1", reason="live Honor test disabled")
def test_live_smoke_one_topic_and_one_thread() -> None:
    collector = HonorClubCollector()
    target = CollectorTarget(
        source_code="HONOR_CLUB",
        product_code="HONOR_POWER2",
        target_url="https://club.honor.com/cn/threadtopic-595-1.html",
        external_id="topic:595",
        config={"topic_id": 595, "request_interval_seconds": 3},
    )
    topic_page = collector.fetch_page(
        CollectionRequest(
            target=target,
            checkpoint=CollectionCheckpoint(page=1, metadata={"page_kind": "topic", "topic_id": 595}),
            limit=1,
        )
    )
    links = collector.parse_records(topic_page)
    assert links
    link = links[0]
    thread_target = CollectorTarget(
        source_code="HONOR_CLUB",
        product_code="HONOR_POWER2",
        target_url=link.payload["thread_url"],
        config=target.config,
    )
    thread_page = collector.fetch_page(
        CollectionRequest(
            target=thread_target,
            checkpoint=CollectionCheckpoint(
                metadata={
                    "page_kind": "thread",
                    "thread_id": link.payload["thread_id"],
                    "listing_data": link.payload,
                }
            ),
        )
    )
    assert collector.parse_records(thread_page)


def test_public_region_and_datetime_attribute_extraction() -> None:
    html = """
    <div class="hbtTbox"><h1>荣耀Power2 体验</h1></div>
    <div class="hbt-tinf hbfTinf"><div class="hbt-tmg">
      <time datetime="2026-10-01 09:15">发表于</time>
      <span class="ip-region">IP属地&#65306;陕西</span>
    </div></div>
    <div class="wapFirstThread">测试正文</div>
    """
    records = parse_thread_page(
        html,
        thread_id="98765",
        thread_url="https://club.honor.com/cn/thread-98765-1-1.html",
        listing_data={},
    )
    assert records[0].payload["published_at"].year == 2026
    raw_data = records[0].payload["raw_data"]
    assert raw_data["ip_location"] == "陕西"
    assert raw_data["region_evidence"] == "public_ip_region"
    assert "IP属地" not in raw_data["ip_location"]
    assert raw_data["published_at_raw"] == "2026-10-01 09:15"
    assert raw_data["published_at_normalized"] == "2026-10-01T09:15:00+08:00"
    assert raw_data["published_at_timezone"] == "Asia/Shanghai"


def test_current_honor_metadata_rows_extract_ip_location_without_guessing_profile_region() -> None:
    html = """
    <div class="hbtTbox"><h1>荣耀 Power2</h1></div>
    <div class="hbt-tinf hbfTinf">
      <div class="hbt-tmg"><span class="newhbtb">LV7</span><span class="newPhonetype">荣耀Power2</span></div>
      <div class="hbt-tmg"><span class="hbt-ptime">2026-10-11 17:15</span><span class="newPhonetype">广西</span></div>
    </div>
    <div class="wapFirstThread">正文</div>
    <div class="hbt-pl" id="pid599801081">
      <div class="hbt-tinf hbt-comm"><span class="hbt-fav">沙发</span></div>
      <div class="hbt-binf"><span class="hbt-lz"><b>LV4</b></span><a class="hbt-fphone">荣耀Power2</a></div>
      <div class="hbt-binf"><span class="hbt-pltime">10-11 20:23:39</span><span class="hbt-lz">广东</span></div>
      <div class="viewContPl">同意</div>
    </div>
    """
    fetched_at = datetime(2026, 10, 28, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    records = parse_thread_page(
        html,
        thread_id="30449103",
        thread_url="https://club.honor.com/cn/thread-30449103-1-1.html",
        listing_data={},
        fetched_at=fetched_at,
    )

    assert records[0].payload["raw_data"]["ip_location"] == "广西"
    assert records[1].payload["raw_data"]["ip_location"] == "广东"
    assert records[0].payload["raw_data"]["profile_region_parse_reason"] == ("profile_region_not_publicly_labeled")
    assert "profile_region" not in records[0].payload["raw_data"]


def test_relative_time_uses_page_fetch_time_and_preserves_raw_value() -> None:
    html = """
    <div class="hbtTbox"><h1>荣耀 Power2</h1></div>
    <div class="hbt-tinf hbfTinf"><div class="hbt-tmg"><span class="hbt-ptime">昨天 11:04</span></div></div>
    <div class="wapFirstThread">正文</div>
    """
    fetched_at = datetime(2026, 10, 28, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    record = parse_thread_page(
        html,
        thread_id="1",
        thread_url="https://club.honor.com/cn/thread-1-1-1.html",
        listing_data={},
        fetched_at=fetched_at,
    )[0]

    assert record.payload["published_at"] == datetime(2026, 10, 27, 11, 4, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert record.payload["raw_data"]["published_at_raw"] == "昨天 11:04"
    assert record.payload["raw_data"]["published_at_parse_status"] == "parsed"


def test_day_relative_time_without_clock_stays_null_with_reason() -> None:
    html = """
    <div class="hbtTbox"><h1>荣耀 Power2</h1></div>
    <div class="hbt-tinf hbfTinf"><div class="hbt-tmg"><span class="hbt-ptime">6 天前</span></div></div>
    <div class="wapFirstThread">正文</div>
    """
    record = parse_thread_page(
        html,
        thread_id="2",
        thread_url="https://club.honor.com/cn/thread-2-1-1.html",
        listing_data={},
        fetched_at=datetime(2026, 10, 28, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
    )[0]

    assert record.payload["published_at"] is None
    assert record.payload["raw_data"]["published_at_raw"] == "6 天前"
    assert record.payload["raw_data"]["published_at_parse_reason"] == ("relative_day_without_time_precision")


def test_device_badges_are_scoped_to_their_own_floor() -> None:
    html = """
    <h1 id="thread_subject">测试反馈</h1>
    <div id="post_100"><div class="authi" data-device-source="荣耀 Power2"></div>
      <div id="postmessage_100">主帖正文</div>
    </div>
    <div id="post_101"><div class="post-meta" data-device-source="荣耀 Magic8"></div>
      <div id="postmessage_101">回复正文</div>
      <div class="comment-item" data-comment-id="501"><span class="fmty">荣耀 Power</span>
        <div class="comment-content">楼中楼正文</div>
      </div>
    </div>
    <div id="post_102"><div id="postmessage_102">无设备的回复</div>
      <div class="comment-item" data-comment-id="502" data-device-source="荣耀 Magic7">
        <div class="comment-content">另一条楼中楼正文</div>
      </div>
    </div>
    """
    records = parse_thread_page(
        html, thread_id="100", thread_url="https://club.honor.com/cn/thread-100-1-1.html", listing_data={}
    )
    devices = {record.external_id: record.payload["raw_data"].get("device_source") for record in records}
    assert devices == {
        "thread:100": "荣耀 Power2",
        "honor_post:101": "荣耀 Magic8",
        "honor_comment:501": "荣耀 Power",
        "honor_post:102": None,
        "honor_comment:502": "荣耀 Magic7",
    }


def test_mobile_device_badge_does_not_read_ip_region_as_model() -> None:
    html = """
    <div class="hbtTbox"><h1>测试反馈</h1></div>
    <div class="hbt-tinf hbfTinf">
      <div class="hbt-tmg"><b>LV5</b></div>
      <div class="hbt-tmg"><span class="hbt-ptime">2026-12-12 12:00</span>
        <span class="newPhonetype">广西</span></div>
      <div class="hbt-tmg"><span class="newPhonetype">荣耀Power2</span></div>
    </div>
    <div class="wapFirstThread">主帖正文</div>
    <div id="pid101" class="hbt-pl">
      <div class="hbt-binf"><span class="newPhonetype">荣耀Magic8</span></div>
      <div class="viewContPl">回复正文</div>
    </div>
    """
    records = parse_thread_page(
        html, thread_id="100", thread_url="https://club.honor.com/cn/thread-100-1-1.html", listing_data={}
    )
    assert records[0].payload["raw_data"]["device_source"] == "荣耀Power2"
    assert records[1].payload["raw_data"]["device_source"] == "荣耀Magic8"
    without_badge = html.replace('<span class="newPhonetype">荣耀Power2</span>', "")
    records = parse_thread_page(
        without_badge, thread_id="100", thread_url="https://club.honor.com/cn/thread-100-1-1.html", listing_data={}
    )
    assert "device_source" not in records[0].payload["raw_data"]


@pytest.mark.parametrize("region_first", [True, False])
def test_shared_fmty_selects_device_badge_in_every_floor(region_first: bool) -> None:
    def badges(device: str, region: str) -> str:
        device_node = f'<span class="fmty">{device}</span>'
        region_node = f'<span class="fmty">{region}</span>'
        return region_node + device_node if region_first else device_node + region_node

    html = f"""
    <h1 id="thread_subject">设备识别</h1>
    <div id="post_100"><div class="authi">{badges("来自&#65306;Power 2", "福建")}</div>
      <div id="postmessage_100">主帖正文</div>
    </div>
    <div id="post_101"><div class="authi">{badges("来自 荣耀 Magic8", "广东")}</div>
      <div id="postmessage_101">回复正文</div>
      <div class="comment-item" data-comment-id="501">
        {badges("来自:荣耀Power", "浙江")}
        <div class="comment-content">楼中楼正文</div>
      </div>
    </div>
    <div id="post_102"><div class="authi"><span class="fmty">福建</span></div>
      <div id="postmessage_102">无设备的回复</div>
    </div>
    <div id="post_103"><div class="authi"><span class="fmty">IP属地&#65306;广东</span></div>
      <div id="postmessage_103">只有属地</div>
    </div>
    """
    records = parse_thread_page(
        html, thread_id="100", thread_url="https://club.honor.com/cn/thread-100-1-1.html", listing_data={}
    )
    devices = {record.external_id: record.payload["raw_data"].get("device_source") for record in records}
    assert devices == {
        "thread:100": "来自\uff1aPower 2",
        "honor_post:101": "来自 荣耀 Magic8",
        "honor_comment:501": "来自:荣耀Power",
        "honor_post:102": None,
        "honor_post:103": None,
    }


def test_attachment_metadata_only_thread_falls_back_to_title() -> None:
    html = """
    <div class="hbtTbox"><h1>荣耀Power2信号不稳定</h1></div>
    <div class="wapFirstThread">
      <div class="imagebox">
        <img src="/static/loading.gif" data-original="//cdn.example.com/IMG_001.jpg?token=secret">
        <div class="attnm"><a href="//cdn.example.com/IMG_001.jpg">IMG_001.jpg</a></div>
        <div class="aimg_tip">文件大小 1.2 MB<br>下载次数: 2</div>
        <span>上传于 2026-12-16 10:23</span>
      </div>
      <span>IMG_001.jpg (1.2 MB, 下载次数: 2)</span>
      <span>点击查看大图</span>
    </div>
    """
    row = parse_thread_page(
        html, thread_id="101", thread_url="https://club.honor.com/cn/thread-101-1-1.html", listing_data={}
    )[0]
    assert row.payload["title"] == row.payload["content"] == "荣耀Power2信号不稳定"
    metadata = row.payload["raw_data"]
    assert metadata["has_image"] is True
    assert metadata["image_count"] == 1
    assert metadata["image_attachments"] == [{"url": "https://cdn.example.com/IMG_001.jpg"}]
    assert metadata["parsed_text_source"] == "title"
    assert metadata["has_analyzable_text"] is True
    assert "secret" not in str(metadata)


def test_attachment_cleaning_preserves_user_caption_and_text() -> None:
    html = """
    <h1 id="thread_subject">续航反馈</h1>
    <div id="post_100"><div id="postmessage_100">
      <p>下载附件后发现无法打开。</p>
      <div class="imagebox">
        <a href="/images/full.jpg"><img src="/images/thumb.jpg"></a>
        <span class="attachment-info">full.jpg<br>下载次数: 1</span>
        <p>这张图显示电量从90%掉到60%。</p>
      </div>
      <p>我在正文里提到 screenshot.jpg</p>
      <p>图片下载失败后系统卡死。</p>
      <blockquote><img src="/images/quote.jpg">引用内容</blockquote>
      <img class="smiley" src="/static/smiley/hello.gif">
    </div></div>
    """
    row = parse_thread_page(
        html, thread_id="100", thread_url="https://club.honor.com/cn/thread-100-1-1.html", listing_data={}
    )[0]
    assert row.payload["content"] == (
        "下载附件后发现无法打开。\n这张图显示电量从90%掉到60%。\n"
        "我在正文里提到 screenshot.jpg\n图片下载失败后系统卡死。"
    )
    assert row.payload["raw_data"]["image_attachments"] == [{"url": "https://club.honor.com/images/full.jpg"}]
    assert row.payload["raw_data"]["parsed_text_source"] == "body"


def test_desktop_adjacent_attachment_list_is_owned_by_its_floor() -> None:
    html = """
    <h1 id="thread_subject">主帖标题</h1>
    <div id="post_100"><div id="postmessage_100">主帖正文</div>
      <div class="pattl"><a href="/images/main.png">main.png</a><span>下载次数&#65306;0</span></div>
    </div>
    <div id="post_101"><div id="postmessage_101">回复正文</div>
      <div class="pattl"><img src="/images/reply.png"><span>(123 KB, 下载次数: 0)</span></div>
    </div>
    """
    main, reply = parse_thread_page(
        html, thread_id="100", thread_url="https://club.honor.com/cn/thread-100-1-1.html", listing_data={}
    )
    assert main.payload["content"] == "主帖正文"
    assert main.payload["raw_data"]["image_attachments"] == [{"url": "https://club.honor.com/images/main.png"}]
    assert reply.payload["content"] == "回复正文"
    assert reply.payload["raw_data"]["image_attachments"] == [{"url": "https://club.honor.com/images/reply.png"}]


def test_image_only_reply_and_nested_comment_are_retained_without_fake_text() -> None:
    html = """
    <div class="hbtTbox"><h1>论坛主题</h1></div>
    <div class="wapFirstThread">主帖正文</div>
    <div class="hbt-pl" id="pid102">
      <div class="viewContPl"><div class="imagebox"><img src="/images/reply.png">
        <span>reply.png</span><span>下载次数: 0</span></div>
        <div class="comment_box"><div class="comment-item" data-comment-id="501">
          <div class="comment-content"><img src="/images/nested.png"></div>
        </div></div>
      </div>
    </div>
    <div class="hbt-pl" id="pid103">
      <div class="viewContPl"><blockquote><img src="/images/quoted.png"></blockquote></div>
    </div>
    """
    main, reply, nested = parse_thread_page(
        html, thread_id="100", thread_url="https://club.honor.com/cn/thread-100-1-1.html", listing_data={}
    )
    assert main.payload["raw_data"]["image_count"] == 0
    assert reply.external_id == "honor_post:102"
    assert nested.external_id == "honor_comment:501"
    assert nested.payload["parent_external_id"] == reply.external_id
    for row, name in ((reply, "reply"), (nested, "nested")):
        assert row.payload["content"] == ""
        metadata = row.payload["raw_data"]
        assert metadata["has_image"] is True
        assert metadata["has_analyzable_text"] is False
        assert metadata["image_count"] == 1
        assert metadata["image_attachments"] == [{"url": f"https://club.honor.com/images/{name}.png"}]
        assert HonorClubCollector().normalize_record(row).content == ""


def test_unresolvable_attachment_links_are_not_saved_or_treated_as_text() -> None:
    html = """
    <h1 id="thread_subject">截图</h1>
    <div class="wapFirstThread"><div class="imagebox">
      <img src="data:image/png;base64,secret">
      <img src="http://127.0.0.1/a.png">
      <img src="https://username:password@cdn.example.com/a.png">
      <img src="/cn/forum.php?mod=attachment&amp;aid=42&amp;token=secret">
      <img src="/static/loading.gif">
    </div></div>
    """
    row = parse_thread_page(
        html, thread_id="101", thread_url="https://club.honor.com/cn/thread-101-1-1.html", listing_data={}
    )[0]
    assert row.payload["content"] == "截图"
    assert row.payload["raw_data"]["image_attachments"] == [{"url": ""}] * 5
    assert row.payload["raw_data"]["image_count"] == 5


def test_no_image_filename_is_not_mistaken_for_attachment_metadata() -> None:
    html = """
    <h1 id="thread_subject">文件问题</h1>
    <div class="wapFirstThread"><p>IMG_001.jpg</p><p>传输之后无法打开</p></div>
    """
    row = parse_thread_page(
        html, thread_id="101", thread_url="https://club.honor.com/cn/thread-101-1-1.html", listing_data={}
    )[0]
    assert row.payload["content"] == "IMG_001.jpg\n传输之后无法打开"
    assert row.payload["raw_data"]["image_attachments"] == []
    assert row.payload["raw_data"]["has_image"] is False


def test_nested_fallback_identity_remains_compatible_with_previous_parser() -> None:
    html = """
    <div class="hbtTbox"><h1>主题</h1></div>
    <div class="wapFirstThread">主帖正文</div>
    <div class="hbt-pl" id="pid102">
      <div class="viewContPl">回复正文</div>
      <div class="comment-item" data-published-at="2026-12-17 10:10">
        <div class="comment-content"><p>信号反馈</p><div class="imagebox">
          <img src="/images/foo.png"><span>foo.png</span></div></div>
      </div>
    </div>
    """
    nested = parse_thread_page(
        html, thread_id="100", thread_url="https://club.honor.com/cn/thread-100-1-1.html", listing_data={}
    )[-1]
    assert nested.payload["content"] == "信号反馈"
    assert nested.external_id == build_fallback_external_id(
        thread_id="100",
        floor="nested:102:1",
        published_at_raw="2026-12-17 10:10",
        content="信号反馈\nfoo.png",
    )


def test_image_attachment_with_dynamic_download_link_keeps_unresolved_marker() -> None:
    html = """
    <h1 id="thread_subject">手机问题截图</h1>
    <div class="wapFirstThread">
      <div class="pattl"><a href="/cn/forum.php?mod=attachment&amp;aid=42">IMG_001.jpg</a>
        <span class="file-size">2 MB</span></div>
    </div>
    """
    row = parse_thread_page(
        html, thread_id="101", thread_url="https://club.honor.com/cn/thread-101-1-1.html", listing_data={}
    )[0]
    assert row.payload["content"] == "手机问题截图"
    assert row.payload["raw_data"]["image_attachments"] == [{"url": ""}]
