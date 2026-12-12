from unittest.mock import patch

import pytest
from collectors.base import CollectorError
from collectors.honor_club.client import HonorHttpResponse
from django.test import override_settings
from rest_framework.test import APIClient

from apps.collection.models import CollectionTargetState, CollectionTask
from apps.reviews.models import ReviewRecord
from apps.sources.models import DataSource, SourceTarget


@pytest.fixture
def shared_forum(db: object) -> SourceTarget:
    _ = db
    source, _ = DataSource.objects.get_or_create(
        code="HONOR_CLUB", defaults={"name": "荣耀俱乐部", "source_type": "COMMUNITY"}
    )
    return SourceTarget.objects.create(
        source=source,
        name="测试共享版块",
        target_type="PRODUCT_FORUM",
        target_url="https://club.honor.com/cn/forum-5268-1.html?filter=dateline",
        is_active=False,
    )


@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=False)
def test_shared_entry_gate_and_configuration(api_client: APIClient, shared_forum: SourceTarget) -> None:
    url = f"/api/v1/source-targets/{shared_forum.pk}/"
    assert api_client.get(url).data["collection_authorized"] is False
    assert api_client.patch(url, {"is_active": True}, format="json").status_code == 400
    with (
        patch("apps.sources.services.target_validation.diagnose_dns", return_value={"dns_status": "PUBLIC"}),
        patch("apps.sources.services.target_validation.HonorClubClient") as client,
    ):
        response = api_client.post(url + "validate/")
    assert response.status_code == 422
    assert response.data["code"] == "AUTHORIZATION_REQUIRED"
    assert response.data["report"]["http_checked"] is False
    assert response.data["report"]["url_valid"] is True
    assert response.data["report"]["network_diagnostics"]["dns_status"] == "PUBLIC"
    client.assert_not_called()
    shared_forum.refresh_from_db()
    assert shared_forum.is_active is False


@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=True)
def test_enable_and_edit_shared_entry(api_client: APIClient, shared_forum: SourceTarget) -> None:
    url = f"/api/v1/source-targets/{shared_forum.pk}/"
    assert api_client.get(url).data["collection_authorized"] is True
    assert api_client.patch(url, {"is_active": True}, format="json").status_code == 200
    assert CollectionTargetState.objects.filter(source_target=shared_forum).exists()
    response = api_client.patch(
        url, {"config_json": {"start_date": "2026-12-10", "end_date": "2026-12-01"}}, format="json"
    )
    assert response.status_code == 400
    response = api_client.patch(
        url, {"config_json": {"start_date": "2026-12-01", "end_date": "2026-12-10"}}, format="json"
    )
    assert response.status_code == 200


@pytest.mark.parametrize("blocked", [None, "HTTP_403", "HTTP_429", "CHALLENGE_PAGE"])
@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=True)
def test_shared_connection_is_bounded_and_does_not_ingest(
    api_client: APIClient, shared_forum: SourceTarget, blocked: str | None
) -> None:
    forum_html = """
    <div id="threadlisttableid" summary="forum_5268">
      <div id="normalthread_120"><a class="list-tit" href="thread-120-1-1.html">测试帖</a></div>
    </div>
    """
    detail_html = '<h1 id="thread_subject">测试帖</h1><div id="postmessage_100">合成反馈</div>'
    detail = (
        CollectorError("测试限制", code=blocked)
        if blocked
        else HonorHttpResponse(detail_html, "https://club.honor.com/cn/thread-120-1-1.html", 200, 12)
    )
    with (
        patch("apps.sources.services.target_validation.diagnose_dns", return_value={"dns_status": "PUBLIC"}),
        patch("apps.sources.services.target_validation._public_addresses", return_value=["8.8.8.8"]),
        patch("apps.sources.services.target_validation.HonorClubClient") as client,
    ):
        get_html = client.return_value.get_html
        get_html.side_effect = [HonorHttpResponse(forum_html, shared_forum.target_url, 200, 10), detail]
        response = api_client.post(f"/api/v1/source-targets/{shared_forum.pk}/validate/")
        assert get_html.call_count == 2
        assert all(call.kwargs["request_interval_seconds"] == 3 for call in get_html.call_args_list)
    assert response.status_code == (422 if blocked else 200)
    assert response.data["code"] == (blocked or "")
    assert response.data["report"]["parsed_thread_count"] == 1
    assert not ReviewRecord.objects.exists()
    assert not CollectionTask.objects.exists()
    if not blocked:
        assert response.data["report"]["sample_detail_checked"] is True
    shared_forum.refresh_from_db()
    assert not shared_forum.is_active
    assert shared_forum.validation_status == ("INVALID" if blocked else "VALID")
    with patch("apps.sources.services.target_validation.HonorClubClient") as client:
        again = api_client.post(f"/api/v1/source-targets/{shared_forum.pk}/validate/")
    assert again.status_code == 409
    assert again.data["code"] == "TEST_COOLDOWN"
    client.assert_not_called()


@override_settings(HONOR_SHARED_COLLECTION_AUTHORIZED=True)
def test_interval_edit_preserves_active_task_and_verified_baseline(
    api_client: APIClient, shared_forum: SourceTarget
) -> None:
    url = f"/api/v1/source-targets/{shared_forum.pk}/"
    assert api_client.patch(url, {"is_active": True}, format="json").status_code == 200
    state = CollectionTargetState.objects.get(source_target=shared_forum)
    state.full_verified = True
    state.save(update_fields=("full_verified",))
    task = CollectionTask.objects.create(
        source_target=shared_forum,
        task_type="INCREMENTAL",
        status="RUNNING",
        last_checkpoint={"phase": "discovery", "scanned_topic_pages": 10},
    )
    for invalid in (0, 2, 61, True, "5"):
        response = api_client.patch(url, {"config_json": {"request_interval_seconds": invalid}}, format="json")
        assert response.status_code == 400
    response = api_client.patch(url, {"config_json": {"request_interval_seconds": 8}}, format="json")
    assert response.status_code == 200
    shared_forum.refresh_from_db()
    state.refresh_from_db()
    task.refresh_from_db()
    assert shared_forum.config_json["request_interval_seconds"] == 8
    assert state.full_verified
    assert task.status == "RUNNING"
    assert task.last_checkpoint["scanned_topic_pages"] == 10
    response = api_client.patch(
        url, {"config_json": {"request_interval_seconds": 8, "start_date": "2026-12-01"}}, format="json"
    )
    assert response.status_code == 400
