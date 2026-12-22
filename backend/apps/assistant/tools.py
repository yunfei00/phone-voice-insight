from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any, Literal

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Count, Max, Min, Q
from django.db.models.functions import Coalesce, TruncDate
from django.shortcuts import get_object_or_404
from django.utils import timezone
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from apps.analysis.models import OpinionAspect
from apps.assistant.rag import hybrid_search
from apps.products.models import Product
from apps.reports import services as report_services
from apps.reviews.models import RecordType, ReviewRecord
from apps.reviews.services.final_corpus import published_feedback_reviews
from apps.reviews.services.thread_tree import (
    annotate_thread_metrics,
    build_reply_tree,
    replies_for_thread,
    serialize_reply_node,
    serialize_thread,
)
from apps.sources.models import DataSource


class ScopedInput(BaseModel):
    # Never accept visibility controls from model-generated arguments.
    _dashboard_scope: bool = PrivateAttr(default=False)


class ToolInput(ScopedInput):
    model_config = ConfigDict(extra="forbid")
    product_id: int | None = Field(default=None, ge=1)
    source_id: int | None = Field(default=None, ge=1)
    start_date: date | None = None
    end_date: date | None = None
    all_time: bool = False

    @model_validator(mode="after")
    def validate_dates(self) -> ToolInput:
        if self.all_time:
            self.start_date = self.end_date = None
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("开始日期不能晚于结束日期")
        return self


class IssueScope(ToolInput):
    topic: str | None = None
    category: str | None = Field(default=None, max_length=80)
    severity: str | None = Field(default=None, max_length=20)
    min_severity: Literal["HIGH", "CRITICAL"] | None = None


class ProductOverviewInput(IssueScope):
    pass


class IssueStatisticsInput(IssueScope):
    limit: int = Field(default=10, ge=1, le=50)


class CompareProductsInput(IssueScope):
    product_ids: list[int] = Field(min_length=2, max_length=5)


class SearchFeedbackInput(ToolInput):
    keyword: str = Field(min_length=1, max_length=120)
    category: str | None = Field(default=None, max_length=80)
    limit: int = Field(default=10, ge=1, le=30)


class IssueEvidenceInput(ToolInput):
    issue_id: str = Field(min_length=3, max_length=180)
    limit: int = Field(default=10, ge=1, le=20)


class FeedbackTrendsInput(IssueScope):
    granularity: Literal["day"] = "day"


class CategoryTrendsInput(ToolInput):
    limit: int = Field(default=8, ge=1, le=12)


class SentimentTrendsInput(ToolInput):
    pass


class ListProductsInput(ScopedInput):
    model_config = ConfigDict(extra="forbid")
    search: str | None = Field(default=None, max_length=80)
    limit: int = Field(default=50, ge=1, le=100)


class QueryPostsInput(ToolInput):
    query: str | None = Field(default=None, max_length=200)
    tags: list[str] = Field(default_factory=list, max_length=10)
    limit: int = Field(default=10, ge=1, le=30)


class PostDetailInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    post_id: int = Field(ge=1)


class ToolOutput(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: Literal["ok", "empty", "partial"] = "ok"
    meta: dict[str, Any] = Field(default_factory=dict)


TOOL_MODELS: dict[str, type[BaseModel]] = {
    "get_matching_evidence": IssueStatisticsInput,
    "list_products": ListProductsInput,
    "query_posts": QueryPostsInput,
    "get_post_detail": PostDetailInput,
    "get_product_overview": ProductOverviewInput,
    "get_issue_statistics": IssueStatisticsInput,
    "compare_products": CompareProductsInput,
    "search_feedback": SearchFeedbackInput,
    "get_issue_evidence": IssueEvidenceInput,
    "get_feedback_trends": FeedbackTrendsInput,
    "get_issue_trends": FeedbackTrendsInput,
    "get_category_trends": CategoryTrendsInput,
    "get_sentiment_trends": SentimentTrendsInput,
}

TOOL_DESCRIPTIONS = {
    "get_matching_evidence": "按当前产品、分类、主题和严重程度查询相关原始反馈证据。",
    "list_products": "列出当前可查询的真实手机产品及其帖子数量。",
    "query_posts": "按关键词或语义查询真实帖子, 可按产品、来源、时间和标签过滤。",
    "get_post_detail": "获取一个真实帖子的正文和完整回复树。",
    "get_product_overview": "查询产品反馈总量、有效反馈量、AI 分析量和明确问题量。",
    "get_issue_statistics": "按产品、来源、时间、分类和严重程度统计明确用户问题; 严重问题使用 min_severity=HIGH。",
    "compare_products": "比较两个至五个产品的问题数量、分类比例和样本可信度。",
    "search_feedback": "在最终有效 AI 语料中检索真实用户反馈。",
    "get_issue_evidence": "获取指定问题的真实原始证据和来源链接。",
    "get_feedback_trends": "查询指定范围内有效反馈和明确问题的按日趋势。",
    "get_issue_trends": "查询指定范围内有效反馈和明确问题的按日趋势; 严重问题趋势使用 min_severity=HIGH。",
    "get_category_trends": "按日统计各一级问题分类的负面反馈趋势。",
    "get_sentiment_trends": "按日统计正面、中性、负面和混合情感反馈趋势。",
}


def _params(value: ToolInput) -> dict[str, Any]:
    params = {key: item for key, item in value.model_dump().items() if item not in (None, "")}
    if value._dashboard_scope:
        params["_dashboard_scope"] = True
    if params.pop("all_time", False) or not (value.start_date and value.end_date):
        queryset = ReviewRecord.objects.all()
        if value._dashboard_scope:
            queryset = queryset.filter(product__in=report_services.visible_products())
        if isinstance(value, CompareProductsInput):
            queryset = queryset.filter(product_id__in=value.product_ids)
        elif value.product_id:
            queryset = queryset.filter(product_id=value.product_id)
        if value.source_id:
            queryset = queryset.filter(source_id=value.source_id)
        bounds = queryset.aggregate(
            earliest=Min(Coalesce("published_at", "collected_at")),
            latest=Max(Coalesce("published_at", "collected_at")),
        )
        today = timezone.localdate()
        earliest = timezone.localdate(bounds["earliest"]) if bounds["earliest"] else today
        latest = max(today, timezone.localdate(bounds["latest"])) if bounds["latest"] else today
        params["start_date"] = value.start_date or min(earliest, value.end_date or earliest)
        params["end_date"] = value.end_date or max(latest, value.start_date or latest)
    return params


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


def _meta(params: dict[str, Any], sample_size: int) -> dict[str, Any]:
    _, _, start_day, end_day = report_services.parse_range(params)
    return {
        "start_date": start_day,
        "end_date": end_day,
        "sample_size": sample_size,
        "data_cutoff": timezone.now(),
        "scope_note": "仅统计通过治理与结构化校验的最终有效 AI 语料。",
    }


def _validate_scope(value: ToolInput) -> None:
    if value.product_id and not Product.objects.filter(pk=value.product_id, is_active=True).exists():
        raise ValueError("产品不存在或已停用")
    if value.source_id and not DataSource.objects.filter(pk=value.source_id, is_active=True).exists():
        raise ValueError("数据来源不存在或已停用")


def list_products(value: ListProductsInput) -> dict[str, Any]:
    queryset = Product.objects.filter(is_active=True).order_by("name")
    if value._dashboard_scope:
        queryset = report_services.visible_products().order_by("name")
    if value.search:
        queryset = queryset.filter(name__icontains=value.search.strip())
    rows = list(
        queryset.annotate(
            post_count=Count("reviews", filter=Q(reviews__record_type=RecordType.THREAD), distinct=True)
        ).values("id", "name", "brand__name", "post_count")[: value.limit]
    )
    return _json_safe(
        {
            "status": "ok" if rows else "empty",
            "products": rows,
            "meta": {"sample_size": len(rows), "data_cutoff": timezone.now(), "scope_note": "仅列出启用产品。"},
        }
    )


def query_posts(value: QueryPostsInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    query = str(params.pop("query", "")).strip()
    tags = list(params.pop("tags", []))
    limit = int(params.pop("limit", 10))
    if query:
        rows, retrieval_meta = hybrid_search(
            query,
            product_id=value.product_id,
            source_id=value.source_id,
            start_date=params.get("start_date"),
            end_date=params.get("end_date"),
            tags=tags,
            limit=limit,
        )
        posts = [row.__dict__ for row in rows]
    else:
        queryset = ReviewRecord.objects.filter(record_type=RecordType.THREAD).select_related("product", "source")
        if value.product_id:
            queryset = queryset.filter(product_id=value.product_id)
        if value.source_id:
            queryset = queryset.filter(source_id=value.source_id)
        if start := params.get("start_date"):
            queryset = queryset.filter(
                Q(published_at__date__gte=start) | Q(published_at__isnull=True, collected_at__date__gte=start)
            )
        if end := params.get("end_date"):
            queryset = queryset.filter(
                Q(published_at__date__lte=end) | Q(published_at__isnull=True, collected_at__date__lte=end)
            )
        queryset = annotate_thread_metrics(queryset).order_by("-activity_at", "-id")[:limit]
        posts = [serialize_thread(thread) for thread in queryset]
        retrieval_meta = {"vector_status": "未请求语义检索", "candidate_count": len(posts), "query": ""}
    return _json_safe(
        {
            "status": "ok" if posts else "empty",
            "posts": posts,
            "meta": {
                **retrieval_meta,
                "sample_size": len(posts),
                "start_date": params.get("start_date"),
                "end_date": params.get("end_date"),
                "data_cutoff": timezone.now(),
                "scope_note": "帖子与回复来自原始采集数据; 语义索引失败时自动降级为关键词检索。",
            },
        }
    )


def get_post_detail(value: PostDetailInput) -> dict[str, Any]:
    thread = get_object_or_404(
        annotate_thread_metrics(
            ReviewRecord.objects.filter(record_type=RecordType.THREAD).select_related("product", "source")
        ),
        pk=value.post_id,
    )
    replies = replies_for_thread(thread)
    tree = build_reply_tree(thread, replies)
    return _json_safe(
        {
            "status": "ok",
            "post": serialize_thread(thread),
            "replies": [serialize_reply_node(node) for node in tree],
            "meta": {
                "sample_size": len(replies),
                "data_cutoff": timezone.now(),
                "scope_note": "回复按 parent_external_id 构建; 孤立回复保留在根节点并标记。",
            },
        }
    )


def get_product_overview(value: ProductOverviewInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    result = report_services.overview(params)
    return _json_safe({"overview": result, "meta": _meta(params, result["ai_analyzed"])})


def matching_evidence(value: IssueStatisticsInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    ids = report_services.issue_aspects(params).values("analysis__content_id")
    rows = list(
        ReviewRecord.objects.filter(pk__in=ids)
        .order_by("-published_at", "-id")
        .values("id", "product_id", "product__name", "title", "content", "source_url", "published_at")[
            : min(value.limit, 20)
        ]
    )
    for row in rows:
        row["content"] = str(row["content"] or "")[:800]
    return _json_safe({"feedback": rows, "meta": _meta(params, len(rows))})


def get_issue_statistics(value: IssueStatisticsInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    limit = int(params.pop("limit", 10))
    rows = report_services.issue_rows(params)
    category = str(params.get("category") or "").strip().upper()
    severity = str(params.get("severity") or "").strip().upper()
    if category:
        rows = [row for row in rows if str(row["category"]).upper() == category]
    if severity:
        rows = [row for row in rows if str(row["severity"]).upper() == severity]
    total_issue_count = len(rows)
    rows = rows[:limit]
    sample_size = sum(int(row["feedback_count"]) for row in rows)
    meta = _meta(params, sample_size)
    meta["total_issue_count"] = total_issue_count
    meta["returned_issue_count"] = len(rows)
    if value.min_severity:
        meta["min_severity"] = value.min_severity
        meta["scope_note"] += (
            f" 仅统计严重程度达到{value.min_severity}及以上的问题反馈; 同一反馈涉及多个问题时可重复计入。"
        )
        if total_issue_count > len(rows):
            meta["scope_note"] += f" 共{total_issue_count}个问题, 当前展示反馈量最高的{len(rows)}个。"
    return _json_safe({"issues": rows, "categories": report_services.categories(params), "meta": meta})


def compare_products(value: CompareProductsInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    product_ids = list(dict.fromkeys(params.pop("product_ids")))
    products = {item.id: item for item in Product.objects.filter(id__in=product_ids, is_active=True)}
    if len(products) != len(product_ids):
        raise ValueError("一个或多个产品不存在或已停用")
    rows = []
    for product_id in product_ids:
        scoped = {**params, "product_id": product_id}
        overview = report_services.overview(scoped)
        rows.append(
            {
                "product_id": product_id,
                "product_name": products[product_id].name,
                "overview": overview,
                "categories": report_services.categories(scoped),
                "top_issues": report_services.issue_rows(scoped)[:5],
                "negative_ratio": (
                    round(overview["explicit_issue_feedback"] / overview["ai_analyzed"], 4)
                    if overview["ai_analyzed"]
                    else None
                ),
                "ratio_denominator": overview["ai_analyzed"],
            }
        )
    return _json_safe({"products": rows, "meta": _meta(params, sum(row["overview"]["ai_analyzed"] for row in rows))})


def search_feedback(value: SearchFeedbackInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    keyword = str(params.pop("keyword"))
    category = str(params.pop("category", "")).upper()
    limit = int(params.pop("limit", 10))
    queryset = published_feedback_reviews().select_related("product", "source")
    if value._dashboard_scope:
        queryset = queryset.filter(product__in=report_services.visible_products())
    start, end, _, _ = report_services.parse_range(params)
    queryset = queryset.filter(
        Q(published_at__gte=start, published_at__lt=end)
        | Q(published_at__isnull=True, collected_at__gte=start, collected_at__lt=end)
    )
    if product_id := params.get("product_id"):
        queryset = queryset.filter(product_id=product_id)
    if source_id := params.get("source_id"):
        queryset = queryset.filter(source_id=source_id)
    queryset = queryset.filter(Q(title__icontains=keyword) | Q(content__icontains=keyword))
    if category:
        content_ids = OpinionAspect.objects.filter(
            analysis__content_id__in=queryset.values("id"), aspect_code=category
        ).values("analysis__content_id")
        queryset = queryset.filter(id__in=content_ids)
    rows = list(
        queryset.values(
            "id",
            "product_id",
            "product__name",
            "source__name",
            "title",
            "content",
            "source_url",
            "published_at",
            "collected_at",
        ).order_by("-published_at", "-collected_at")[:limit]
    )
    for row in rows:
        row["content"] = str(row["content"])[:800]
    return _json_safe({"feedback": rows, "meta": _meta(params, len(rows)), "keyword": keyword})


def get_issue_evidence(value: IssueEvidenceInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    issue_id = str(params.pop("issue_id"))
    limit = int(params.pop("limit", 10))
    detail = report_services.issue_detail(issue_id, params)
    detail["evidence"] = detail["evidence"][:limit]
    return _json_safe({"issue": detail, "meta": _meta(params, len(detail["evidence"]))})


def get_category_trends(value: CategoryTrendsInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    limit = int(params.pop("limit", 8))
    _, _, start_day, end_day = report_services.parse_range(params)
    grouped = list(
        report_services.issue_aspects(params)
        .annotate(day=TruncDate(Coalesce("analysis__content__published_at", "analysis__content__collected_at")))
        .values("day", "aspect_code")
        .annotate(count=Count("analysis__content_id", distinct=True))
        .order_by("day")
    )
    domain_labels, _ = report_services.taxonomy_labels()
    totals: dict[str, int] = {}
    for row in grouped:
        code = str(row["aspect_code"])
        totals[code] = totals.get(code, 0) + int(row["count"])
    selected = [code for code, _ in sorted(totals.items(), key=lambda item: item[1], reverse=True)[:limit]]
    dates: list[date] = []
    cursor = start_day
    while cursor <= end_day:
        dates.append(cursor)
        cursor += timedelta(days=1)
    lookup = {(row["day"], str(row["aspect_code"])): int(row["count"]) for row in grouped}
    series = [
        {"name": domain_labels.get(code, code), "data": [lookup.get((day, code), 0) for day in dates]}
        for code in selected
    ]
    return _json_safe(
        {
            "dates": dates,
            "categories": [domain_labels.get(code, code) for code in selected],
            "series": series,
            "meta": {
                "start_date": start_day,
                "end_date": end_day,
                "sample_size": sum(totals.get(code, 0) for code in selected),
                "data_cutoff": timezone.now(),
                "scope_note": "按日统计最终有效语料中的负面问题反馈, 仅展示所选周期累计量最高的分类。",
            },
        }
    )


def get_sentiment_trends(value: SentimentTrendsInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    _, _, start_day, end_day = report_services.parse_range(params)
    grouped = list(
        report_services.accepted_analyses(params)
        .annotate(day=TruncDate(Coalesce("content__published_at", "content__collected_at")))
        .values("day", "overall_sentiment")
        .annotate(count=Count("content_id", distinct=True))
    )
    labels = {"POSITIVE": "正面", "NEUTRAL": "中性", "NEGATIVE": "负面", "MIXED": "混合"}
    order = ("POSITIVE", "NEUTRAL", "NEGATIVE", "MIXED")
    lookup = {(row["day"], row["overall_sentiment"]): int(row["count"]) for row in grouped}
    dates: list[date] = []
    cursor = start_day
    while cursor <= end_day:
        dates.append(cursor)
        cursor += timedelta(days=1)
    series = [
        {"name": labels[key], "data": [lookup.get((day, key), 0) for day in dates]}
        for key in order
        if any(lookup.get((day, key), 0) for day in dates)
    ]
    return _json_safe(
        {
            "dates": dates,
            "series": series,
            "meta": {
                "start_date": start_day,
                "end_date": end_day,
                "sample_size": sum(int(row["count"]) for row in grouped),
                "data_cutoff": timezone.now(),
                "scope_note": "按日统计最终有效 AI 分析语料的整体情感, 每条反馈按其整体情感计数一次。",
            },
        }
    )


def get_feedback_trends(value: FeedbackTrendsInput) -> dict[str, Any]:
    _validate_scope(value)
    params = _params(value)
    params.pop("granularity", None)
    rows = report_services.trends(params)
    if value.min_severity:
        meta = _meta(params, sum(row["explicit_issues"] for row in rows))
        meta["min_severity"] = value.min_severity
        meta["scope_note"] += f" 每日去重统计严重程度达到{value.min_severity}及以上的问题反馈。"
    else:
        meta = _meta(params, sum(row["valid_feedback"] for row in rows))
    return _json_safe({"trends": rows, "meta": meta})


TOOL_HANDLERS: dict[str, Callable[[Any], dict[str, Any]]] = {
    "get_matching_evidence": matching_evidence,
    "list_products": list_products,
    "query_posts": query_posts,
    "get_post_detail": get_post_detail,
    "get_product_overview": get_product_overview,
    "get_issue_statistics": get_issue_statistics,
    "compare_products": compare_products,
    "search_feedback": search_feedback,
    "get_issue_evidence": get_issue_evidence,
    "get_feedback_trends": get_feedback_trends,
    "get_issue_trends": get_feedback_trends,
    "get_category_trends": get_category_trends,
    "get_sentiment_trends": get_sentiment_trends,
}


def _build_langchain_tool(name: str) -> StructuredTool:
    model = TOOL_MODELS[name]
    handler = TOOL_HANDLERS[name]

    def invoke(**arguments: Any) -> dict[str, Any]:
        return handler(model.model_validate(arguments))

    return StructuredTool.from_function(
        func=invoke,
        name=name,
        description=TOOL_DESCRIPTIONS[name],
        args_schema=model,
    )


LANGCHAIN_TOOLS: dict[str, StructuredTool] = {name: _build_langchain_tool(name) for name in TOOL_MODELS}


RAW_TOOLS = {"query_posts", "get_post_detail"}


def tool_specs(*, dashboard_scope: bool = False) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": TOOL_DESCRIPTIONS[name],
                "parameters": model.model_json_schema(),
            },
        }
        for name, model in TOOL_MODELS.items()
        if not dashboard_scope or name not in RAW_TOOLS
    ]


def _product_chart_metric(row: Any, metric: str) -> int:
    if not isinstance(row, dict):
        return 0
    overview = row.get("overview")
    if not isinstance(overview, dict):
        return 0
    return int(overview.get(metric) or 0)


def _chart_spec(name: str, result: dict[str, Any]) -> dict[str, Any] | None:
    """Build a versioned chart contract from trusted business-tool results."""
    meta: dict[str, Any] = {}
    if isinstance(result.get("meta"), dict):
        meta = result["meta"]
    chart: dict[str, Any] | None = None

    if name in {"get_feedback_trends", "get_issue_trends"}:
        rows = result.get("trends")
        if isinstance(rows, list) and rows:
            chart = {
                "chart_id": "feedback-trends",
                "chart_type": "line",
                "title": "用户反馈趋势",
                "description": "按日统计有效反馈与明确问题",
                "x_axis": {
                    "type": "category",
                    "name": "日期",
                    "data": [str(row["date"]) for row in rows],
                },
                "y_axis": {"type": "value", "name": "反馈数量"},
                "series": [
                    {
                        "name": "有效反馈",
                        "type": "line",
                        "data": [int(row.get("valid_feedback") or 0) for row in rows],
                    },
                    {
                        "name": "明确问题",
                        "type": "line",
                        "data": [int(row.get("explicit_issues") or 0) for row in rows],
                    },
                ],
            }
            if minimum := meta.get("min_severity"):
                label = "严重级别问题" if minimum == "CRITICAL" else "严重问题"
                chart.update(
                    chart_id="severe-issue-trends",
                    title=f"{label}趋势",
                    description=f"按日去重统计{label}反馈",
                    series=[{"name": label, "type": "line", "data": chart["series"][1]["data"]}],
                )
    elif name == "get_issue_statistics":
        rows = result.get("categories")
        data = [
            {
                "name": str(row.get("name") or row.get("code") or "未分类"),
                "value": int(row.get("feedback_count") or 0),
            }
            for row in rows or []
            if int(row.get("feedback_count") or 0) > 0
        ]
        if data:
            label = "问题"
            if minimum := meta.get("min_severity"):
                label = "严重级别问题" if minimum == "CRITICAL" else "严重问题"
            chart = {
                "chart_id": "issue-category-distribution",
                "chart_type": "donut",
                "title": f"{label}分类分布",
                "description": f"各一级分类{label}反馈量",
                "series": [{"name": "问题反馈", "type": "pie", "data": data}],
            }
            issue_rows = result.get("issues")
            if isinstance(issue_rows, list) and issue_rows:
                ranked = issue_rows[:10]
                chart["additional_charts"] = [
                    {
                        "chart_id": "top-issues",
                        "chart_type": "horizontal_bar",
                        "title": f"TOP {label}排名",
                        "description": "按明确问题反馈量排序, 最多展示前十项",
                        "x_axis": {
                            "type": "category",
                            "name": "问题",
                            "data": [str(row.get("name") or row.get("topic_code") or "未命名") for row in ranked],
                        },
                        "y_axis": {"type": "value", "name": "反馈量"},
                        "series": [
                            {
                                "name": "反馈量",
                                "type": "bar",
                                "data": [int(row.get("feedback_count") or 0) for row in ranked],
                            }
                        ],
                    }
                ]
    elif name == "get_category_trends":
        dates, rows = result.get("dates"), result.get("series")
        if isinstance(dates, list) and isinstance(rows, list) and rows:
            chart = {
                "chart_id": "category-trends",
                "chart_type": "stacked_bar",
                "title": "问题分类趋势",
                "description": "按日统计各一级分类的负面问题反馈量",
                "x_axis": {"type": "category", "name": "日期", "data": [str(day) for day in dates]},
                "y_axis": {"type": "value", "name": "问题反馈量"},
                "series": [{"name": str(row["name"]), "type": "bar", "data": row["data"]} for row in rows],
            }
    elif name == "get_sentiment_trends":
        dates, rows = result.get("dates"), result.get("series")
        if isinstance(dates, list) and isinstance(rows, list) and rows:
            chart = {
                "chart_id": "sentiment-trends",
                "chart_type": "line",
                "title": "用户情感趋势",
                "description": "按日统计正面、中性、负面和混合情感反馈",
                "x_axis": {"type": "category", "name": "日期", "data": [str(day) for day in dates]},
                "y_axis": {"type": "value", "name": "反馈数量"},
                "series": [{"name": str(row["name"]), "type": "line", "data": row["data"]} for row in rows],
            }
    elif name == "compare_products":
        rows = result.get("products")
        if isinstance(rows, list) and rows:
            chart = {
                "chart_id": "product-feedback-comparison",
                "chart_type": "bar",
                "title": "产品反馈对比",
                "description": "从有效反馈、AI 分析量和明确问题三个维度比较产品",
                "x_axis": {
                    "type": "category",
                    "name": "产品",
                    "data": [str(row.get("product_name") or "") for row in rows],
                },
                "y_axis": {"type": "value", "name": "反馈数量"},
                "series": [
                    {
                        "name": "有效反馈",
                        "type": "bar",
                        "data": [_product_chart_metric(row, "valid_feedback") for row in rows],
                    },
                    {
                        "name": "AI 已分析",
                        "type": "bar",
                        "data": [_product_chart_metric(row, "ai_analyzed") for row in rows],
                    },
                    {
                        "name": "明确问题",
                        "type": "bar",
                        "data": [_product_chart_metric(row, "explicit_issue_feedback") for row in rows],
                    },
                ],
            }

    if chart is None:
        return None

    chart.update(
        {
            "type": "chart",
            "version": 1,
            "meta": {
                "start_date": str(meta["start_date"]) if meta.get("start_date") else None,
                "end_date": str(meta["end_date"]) if meta.get("end_date") else None,
                "sample_size": meta.get("sample_size"),
                "scope_note": meta.get("scope_note"),
            },
        }
    )
    return chart


def execute_tool(name: str, arguments: dict[str, Any], *, dashboard_scope: bool = False) -> dict[str, Any]:
    model = TOOL_MODELS.get(name)
    handler = TOOL_HANDLERS.get(name)
    if model is None or handler is None:
        raise ValueError("不支持的业务工具")
    arguments = dict(arguments)
    if (
        "limit" in model.model_fields
        and isinstance(arguments.get("limit"), (int, float))
        and not isinstance(arguments["limit"], bool)
    ):
        arguments["limit"] = max(
            1,
            min(
                int(arguments["limit"]),
                50 if name == "get_issue_statistics" else 30 if name == "search_feedback" else 20,
            ),
        )
    started = time.perf_counter()
    if dashboard_scope:
        if name in RAW_TOOLS:
            raise ValueError("普通用户仅可检索已发布反馈")
        value = model.model_validate(arguments)
        if not isinstance(value, ScopedInput):
            raise ValueError("工具不可用")
        value._dashboard_scope = True
        ids = set(value.product_ids) if isinstance(value, CompareProductsInput) else set()
        if isinstance(value, ToolInput) and value.product_id:
            ids.add(value.product_id)
        if ids and report_services.visible_products().filter(pk__in=ids).count() != len(ids):
            raise ValueError("产品不可用")
        result = handler(value)
    else:
        result = LANGCHAIN_TOOLS[name].invoke(arguments)
    result.setdefault("status", "ok")
    result.setdefault("meta", {})["tool_elapsed_ms"] = round((time.perf_counter() - started) * 1000)
    chart = _chart_spec(name, result)
    if chart:
        result["chart"] = chart
    return ToolOutput.model_validate(result).model_dump()
