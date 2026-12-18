from __future__ import annotations

from apps.assistant.tools import _chart_spec


def test_feedback_trends_builds_versioned_line_chart() -> None:
    result = {
        "trends": [
            {"date": "2026-12-01", "valid_feedback": 12, "explicit_issues": 3},
            {"date": "2026-12-02", "valid_feedback": 18, "explicit_issues": 5},
        ],
        "meta": {
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
            "sample_size": 30,
            "scope_note": "仅统计有效反馈。",
        },
    }

    chart = _chart_spec("get_feedback_trends", result)

    assert chart is not None
    assert chart["type"] == "chart"
    assert chart["version"] == 1
    assert chart["chart_type"] == "line"
    assert chart["x_axis"]["data"] == ["2026-12-01", "2026-12-02"]
    assert chart["series"][0]["data"] == [12, 18]
    assert chart["series"][1]["data"] == [3, 5]
    assert chart["meta"]["sample_size"] == 30


def test_empty_trends_do_not_create_an_empty_chart() -> None:
    assert _chart_spec("get_feedback_trends", {"trends": [], "meta": {}}) is None


def test_category_statistics_builds_donut_chart() -> None:
    result = {
        "categories": [{"code": "NET", "name": "通信连接", "feedback_count": 7}],
        "meta": {},
    }

    chart = _chart_spec("get_issue_statistics", result)

    assert chart is not None
    assert chart["chart_type"] == "donut"
    assert chart["series"][0]["data"] == [{"name": "通信连接", "value": 7}]
