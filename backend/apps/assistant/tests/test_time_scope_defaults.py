from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.assistant.orchestrator import _resolve_default_time_scope, _time_context


@pytest.mark.parametrize("phrase", ["现在", "目前", "当前"])
def test_current_state_words_mean_last_30_days(phrase: str) -> None:
    _, filters = _time_context(f"查看{phrase}的用户反馈趋势")
    today = timezone.localdate()

    assert filters == {
        "start_date": (today - timedelta(days=29)).isoformat(),
        "end_date": today.isoformat(),
    }


def test_undated_question_defaults_to_all_history() -> None:
    context, filters = _time_context("统计用户最关注的问题")
    resolved, using_default = _resolve_default_time_scope(filters, {})

    assert filters == {}
    assert resolved == {"all_time": True}
    assert using_default is True
    assert context


def test_follow_up_preserves_previous_explicit_time_scope() -> None:
    previous_scope = {"start_date": "2026-11-01", "end_date": "2026-11-30"}

    resolved, using_default = _resolve_default_time_scope({}, previous_scope)

    assert resolved == {}
    assert using_default is False


def test_explicit_all_history_is_not_replaced_by_default() -> None:
    _, filters = _time_context("查看全部历史用户反馈")
    resolved, using_default = _resolve_default_time_scope(filters, {})

    assert resolved == {"all_time": True}
    assert using_default is False
