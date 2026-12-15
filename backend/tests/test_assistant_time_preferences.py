from datetime import date
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.accounts.models import UserPagePreference
from apps.assistant.orchestrator import _apply_time_filters, _month_ranges, _time_context
from apps.assistant.serializers import AssistantChatRequestSerializer
from apps.assistant.tools import ProductOverviewInput, _params


def test_legacy_assistant_preferences_are_removed(api_client: APIClient) -> None:
    user = get_user_model().objects.get(username="test-admin")
    row = UserPagePreference.objects.create(
        user=user,
        page_key="ai-assistant",
        settings={"product_id": 1, "source_id": None, "start_date": "all", "end_date": "invalid"},
    )
    path = "/api/v1/page-preferences/ai-assistant/"
    response = api_client.get(path)
    assert response.status_code == 200
    assert response.json() == {}
    row.refresh_from_db()
    assert row.settings == response.json()
    response = api_client.put(path, {"product_id": 2, "start_date": "all", "end_date": None}, format="json")
    assert response.status_code == 200
    row.refresh_from_db()
    assert row.settings == {}
    issues_path = "/api/v1/page-preferences/issues/"
    response = api_client.put(issues_path, {"start_date": "all", "end_date": ""}, format="json")
    assert response.status_code == 200
    assert response.json()["start_date"] == "all"


def test_legacy_all_does_not_break_chat_request() -> None:
    payload = {"request_id": str(uuid4()), "content": "有哪些用户反馈?"}
    serializer = AssistantChatRequestSerializer(data={**payload, "start_date": "all", "end_date": "all"})
    assert serializer.is_valid(), serializer.errors
    assert "start_date" not in serializer.validated_data
    assert "end_date" not in serializer.validated_data
    serializer = AssistantChatRequestSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    serializer = AssistantChatRequestSerializer(data={**payload, "start_date": "invalid"})
    assert not serializer.is_valid()


def test_explicit_all_history_and_relative_dates() -> None:
    _, filters = _time_context("查询全部历史数据")
    assert filters == {"all_time": True}
    args = {"start_date": "invalid", "end_date": "invalid"}
    _apply_time_filters(args, filters)
    assert args == {"all_time": True}
    _, recent = _time_context("最近7天有哪些问题")
    _apply_time_filters(args, recent)
    assert "all_time" not in args
    assert date.fromisoformat(args["start_date"]) <= date.fromisoformat(args["end_date"])


def test_all_history_without_records_has_valid_bounds(db: object) -> None:
    _ = db
    params = _params(ProductOverviewInput())
    assert isinstance(params["start_date"], date)
    assert params["start_date"] <= params["end_date"]
    assert "all_time" not in params


def test_calendar_ranges() -> None:
    with patch("apps.assistant.orchestrator.timezone.localdate", return_value=date(2026, 12, 12)):
        assert _time_context("上个月的问题")[1] == {"start_date": "2026-11-01", "end_date": "2026-11-30"}
        assert _time_context("最近7天")[1] == {"start_date": "2026-12-06", "end_date": "2026-12-12"}
        assert _time_context("2026-10-01 至 2026-10-29")[1] == {"start_date": "2026-10-01", "end_date": "2026-10-29"}
        assert _month_ranges("对比今年10月和11月") == [
            {"start_date": "2026-10-01", "end_date": "2026-10-31"},
            {"start_date": "2026-11-01", "end_date": "2026-11-30"},
        ]


def test_structured_analysis_preferences_are_persisted_per_user(api_client: APIClient) -> None:
    path = "/api/v1/page-preferences/structured-analysis/"
    saved = {"brand_id": 11, "product_id": 2}
    assert api_client.put(path, saved, format="json").status_code == 200
    assert api_client.get(path).json() == saved
    assert api_client.put(path, {"brand_id": -1}, format="json").status_code == 400
    assert api_client.get(path).json() == saved
    other = get_user_model().objects.create_user(username="other-scope-user")
    other_client = APIClient()
    other_client.force_authenticate(user=other)
    assert other_client.get(path).json() == {}
    all_scope = {"brand_id": None, "product_id": None}
    assert api_client.put(path, all_scope, format="json").status_code == 200
    assert api_client.get(path).json() == all_scope
