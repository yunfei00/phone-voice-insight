# ruff: noqa: RUF001
"""V2.3 manually stepped evaluations, using the production orchestrator in isolated conversations."""

from __future__ import annotations

import time
import uuid
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers

from apps.assistant.model_pool import configured_pool
from apps.assistant.models import AssistantBenchmark, AssistantConversation, AssistantMessage, MessageStatus
from apps.assistant.orchestrator import AssistantOrchestrator, prepare_chat
from apps.products.models import Product

Row = dict[str, Any]
OV = "get_product_overview"
IS = "get_issue_statistics"
TR = "get_issue_trends"
EV = "get_matching_evidence"
CP = "compare_products"
REASONS = (
    "产品识别错误",
    "时间范围错误",
    "数据不准确",
    "没有理解问题",
    "上下文丢失",
    "缺少图表",
    "分析不够深入",
    "其他",
)


def suite(a: Product, b: Product) -> list[Row]:
    cases: list[Row] = []

    def add(
        group: str,
        q: str,
        tool: str,
        days: int = 30,
        *,
        products: list[int] | None = None,
        follow: bool = False,
        category: str = "",
        high: bool = False,
        chart: bool = False,
    ) -> None:
        cases.append(
            dict(
                group=group,
                question=q,
                tool=tool,
                days=days,
                products=products if products is not None else [a.pk],
                follow=follow,
                category=category,
                high=high,
                chart=chart,
            )
        )

    for i, days in enumerate((1, 3, 5, 7, 10, 14, 15, 21, 28, 30, 45, 60, 90, 120, 180)):
        item = a if i % 2 == 0 else b
        name = (item.name, item.name.replace(" ", ""), item.name.upper(), item.name.lower(), " ".join(item.name))[i % 5]
        add("产品识别", f"{name} 最近{days}天反馈概况", OV, days, products=[item.pk])
        add("日期解析", f"过去 {days} 天{a.name}有哪些主要问题？", IS, days)
    groups = [("通信", "NET"), ("电池", "BAT"), ("屏幕", "DISP"), ("发热", "THERM"), ("拍照", "CAM")]
    for word, code in groups:
        for days in (7, 30, 60):
            add("问题统计", f"{a.name}近{days}天{word}方面有哪些严重问题？", IS, days, category=code, high=True)
        add("连续追问", f"{a.name}最近60天有哪些严重问题？", IS, 60, high=True)
        add("连续追问", word + "方面呢？", IS, 60, follow=True, category=code, high=True)
        add("连续追问", "画一个趋势图", TR, 60, follow=True, category=code, high=True, chart=True)
        add("连续追问", "换成7天", TR, 7, follow=True, category=code, high=True, chart=True)
        for days in (14, 30):
            add(
                "产品对比",
                f"对比{a.name}和{b.name}最近{days}天的{word}问题",
                CP,
                days,
                products=[a.pk, b.pk],
                category=code,
            )
            add("趋势图表", f"{a.name}近{days}天{word}问题走势", TR, days, category=code, chart=True)
            add("原始证据", f"{a.name}近{days}天{word}问题有哪些典型案例和原话？", EV, days, category=code)
    for q, days in [("全部历史", 0), ("不限时间", 0), ("最近七天", 7), ("过去两周", 14), ("近六十天", 60)]:
        add("边界条件", f"{a.name} {q}的反馈概况", OV, days)
    return cases


def score(case: Row, msg: AssistantMessage, elapsed: int) -> Row:
    trace = msg.tool_trace
    ok = msg.status == MessageStatus.COMPLETED and bool(trace)
    args = trace[0]["arguments"] if trace else {}
    ids = args.get("product_ids") or [args.get("product_id")]
    day = timezone.localdate(msg.created_at)
    days = case["days"]
    dates = (
        (args.get("start_date") == str(day - timedelta(days=days - 1)) and args.get("end_date") == str(day))
        if days
        else args.get("all_time") is True
    )
    data = [r["result"] for r in msg.tool_result["results"]] if "results" in msg.tool_result else [msg.tool_result]
    checks: Row = {
        "产品": ok and set(ids) == set(case["products"]),
        "日期": ok and dates,
        "工具": ok and any(t["tool"] == case["tool"] for t in trace),
        "筛选": ok
        and (args.get("category") or "") == case["category"]
        and (args.get("min_severity") == "HIGH") == case["high"],
    }
    if case["follow"]:
        checks["上下文"] = bool(all(checks.values()) and trace[0].get("follow_up"))
    if case["chart"]:
        checks["图表"] = ok and any((r.get("chart") or {}).get("chart_type") == "line" for r in data)
    sample = any(r.get("meta", {}).get("sample_size", 0) > 0 for r in data)
    if case["tool"] == EV and ok:
        if any(r.get("overview", {}).get("explicit_issue_feedback") == 0 for r in data) and any(
            r.get("issues") == [] for r in data
        ):
            sample = False
            checks.pop("工具")
        else:
            checks["证据"] = bool(msg.evidence)
    if case["tool"] == TR:
        sample = any(point.get("explicit_issues", 0) > 0 for r in data for point in r.get("trends", []))
    if case["tool"] == CP:
        sample = any(
            bool(r.get("products")) and all(p.get("overview", {}).get("ai_analyzed", 0) > 0 for p in r["products"])
            for r in data
        )
    state = (
        "失败"
        if not ok
        else "不符"
        if not all(v for k, v in checks.items() if k != "证据")
        else "无样本"
        if not sample
        else "通过"
        if all(checks.values())
        else "不符"
    )
    return dict(
        state=state,
        checks=checks,
        elapsed=elapsed,
        tokens=msg.total_tokens,
        model=msg.model_name_snapshot,
        error=msg.error_code,
        tools=[t["tool"] for t in trace],
        actual=args,
        answer=msg.content[:1500],
    )


def summary(run: AssistantBenchmark) -> Row:
    rows = run.results
    metrics: Row = {}
    for row in rows:
        for key, value in row.get("checks", {}).items():
            pair = metrics.setdefault(key, [0, 0])
            pair[0] += int(value)
            pair[1] += 1
    return dict(
        id=str(run.pk),
        status=run.status,
        model=run.model,
        created=run.created_at,
        total=len(run.cases),
        done=len(rows),
        passed=sum(r["state"] == "通过" for r in rows),
        failed=sum(r["state"] == "失败" for r in rows),
        empty=sum(r["state"] == "无样本" for r in rows),
        metrics=metrics,
        elapsed=sum(r["elapsed"] for r in rows),
        tokens=sum(r["tokens"] or 0 for r in rows),
        reported=sum(r["tokens"] is not None for r in rows),
    )


def step(run: AssistantBenchmark, index: int) -> None:
    with transaction.atomic():
        run = AssistantBenchmark.objects.select_for_update().get(pk=run.pk)
        stale = run.updated_at < timezone.now() - timedelta(seconds=settings.ASSISTANT_MAX_EXECUTION_SECONDS + 60)
        if index != len(run.results) or index >= len(run.cases) or (run.status == "RUNNING" and not stale):
            raise serializers.ValidationError("进度已变化或本题正在执行，请刷新。")
        profile = next(
            (p for _, p in configured_pool() if p.pk == run.profile_id and p.available and p.model == run.model), None
        )
        if not profile:
            raise serializers.ValidationError("评测模型已变更或停用。")
        case = run.cases[index]
        if not case["follow"] or not run.conversation_id or (stale and run.status == "RUNNING"):
            if run.conversation:
                run.conversation.delete()
            run.conversation = AssistantConversation.objects.create(user=run.user, title="评测临时会话")
        run.status = "RUNNING"
        run.save()
        claim = run.updated_at
    started = time.monotonic()
    try:
        conversation = run.conversation
        assert conversation is not None
        message, _ = prepare_chat(conversation, request_id=uuid.uuid4(), content=case["question"])
        agent = AssistantOrchestrator(conversation, message)
        agent.profiles = [profile]
        for _event in agent.stream(case["question"], {}):
            pass
        message.refresh_from_db()
        row = score(case, message, round((time.monotonic() - started) * 1000))
    except Exception:
        row = dict(
            state="失败", error="执行异常", elapsed=round((time.monotonic() - started) * 1000), tokens=None, checks={}
        )
    with transaction.atomic():
        run = AssistantBenchmark.objects.select_for_update().get(pk=run.pk)
        if run.updated_at != claim:
            return
        run.results = [*run.results, row]
        done = len(run.results) == len(run.cases)
        run.status = "DONE" if done else "READY"
        if done or not run.cases[index + 1]["follow"]:
            if run.conversation:
                run.conversation.delete()
            run.conversation = None
        run.save()
