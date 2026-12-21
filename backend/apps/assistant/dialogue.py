# ruff: noqa: RUF001
"""Versioned business vocabulary, intent resolution and bounded conversation memory."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from apps.products.models import Product
from apps.reports.services import taxonomy_labels

Scope = dict[str, Any]
DATES = ("start_date", "end_date", "all_time")
KEYS = ("product_id", "product_ids", "source_id", "category", "topic", "min_severity", "severity", *DATES)
DOMAINS = {
    "通信": "NET",
    "网络": "NET",
    "信号": "NET",
    "续航": "BAT",
    "充电": "BAT",
    "电池": "BAT",
    "发热": "THERM",
    "温控": "THERM",
    "卡顿": "PERF",
    "流畅": "PERF",
    "屏幕": "DISP",
    "拍照": "CAM",
    "相机": "CAM",
    "售后": "SERVICE",
}
TOPICS = {
    "移动网络": "NET.CELLULAR",
    "蜂窝": "NET.CELLULAR",
    "蓝牙": "NET.WIFI_BLUETOOTH",
    "wifi": "NET.WIFI_BLUETOOTH",
    "gps": "NET.LOCATION",
    "定位问题": "NET.LOCATION",
}
ACTIONS = {
    "issues": "get_issue_statistics",
    "trend": "get_issue_trends",
    "compare": "compare_products",
    "evidence": "get_matching_evidence",
    "overview": "get_product_overview",
    "catalog": "list_products",
}
RULES = """业务知识 v2.1：讨论量不等于故障率；吐槽指明确负面反馈。严重问题按 HIGH 和 CRITICAL 筛选。
问题排名按反馈量，同一反馈可涉及多个主题；按日趋势按反馈去重。增长需同时关注基数与分析覆盖率。
目录的帖子数为原始主帖数量。原始证据只能引用工具返回的原文。历史摘要只用于理解指代，数字必须重新查询。
优先调用 resolve_intent 表达查询意图，仅填写用户明确修改的筛选项。未提及的条件留空。
例如“通信方面呢”延续上轮，category=NET；“两款比一下”比较最近讨论的两款；“看原话”提取对应证据。
单产品问题增减、环比分析用 investigation=change，原因及案例调查用 investigation=causes，普通查询用 none。
独立新问题使用 new，追问使用 follow，换话题使用 reset。特殊查询仍可直接使用原业务工具。"""


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    investigation: Literal["none", "change", "causes"] = "none"
    relation: Literal["new", "follow", "reset"]
    action: Literal["keep", "issues", "trend", "compare", "evidence", "overview", "catalog", "issues_and_trend"]
    product_ids: list[int] = Field(default_factory=list, max_length=5)
    source_id: int | None = Field(default=None, ge=1)
    category: str | None = None
    topic: str | None = None
    min_severity: Literal["HIGH", "CRITICAL"] | None = None
    clear: list[Literal["products", "source", "category", "severity", "time"]] = Field(default_factory=list)


def intent_spec() -> Scope:
    return {
        "type": "function",
        "function": {
            "name": "resolve_intent",
            "description": "解析业务请求与追问，服务端根据校验后的条件执行查询。",
            "parameters": Intent.model_json_schema(),
        },
    }


def knowledge(memory: Scope) -> str:
    domains, topics = taxonomy_labels()
    return (
        RULES
        + "\n"
        + json.dumps({"分类": domains, "主题": topics, "会话状态": memory}, ensure_ascii=False, default=str)
    )


def compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def products_in(question: str) -> list[int]:
    names: dict[str, set[int]] = {}
    for product in Product.objects.filter(is_active=True).select_related("brand").prefetch_related("aliases"):
        name = compact(product.name)
        short = name.removeprefix(compact(product.brand.name))
        variants = {name, *(compact(a.alias) for a in product.aliases.all())}
        if len(short) >= 3 and re.search("[a-z]", short):
            variants.update((short, compact(product.brand.code) + short))
        for variant in variants:
            if variant:
                names.setdefault(variant, set()).add(product.pk)
    text = compact(question)
    occupied: list[tuple[int, int]] = []
    found: list[tuple[int, int]] = []
    for name in sorted(names, key=len, reverse=True):
        pattern = re.escape(name)
        if re.match("[a-z]", name):
            pattern = r"(?<![a-z])" + pattern
        if re.search("[a-z0-9]$", name):
            pattern += r"(?![a-z0-9])"
        for match in re.finditer(pattern, text):
            if any(match.start() < end and start < match.end() for start, end in occupied):
                continue
            occupied.append(match.span())
            if len(names[name]) != 1:
                raise ValueError("产品别名对应多个型号，请补充品牌或完整型号")
            found.append((match.start(), next(iter(names[name]))))
    return list(dict.fromkeys(pk for _, pk in sorted(found)))


def reset_requested(q: str) -> bool:
    return any(x in q for x in ("换个话题", "换话题", "清空上下文", "重新开始", "忘掉之前", "新的话题"))


def resolve(q: str, previous: Scope, explicit: Scope, dates: Scope, intent: Intent | None) -> tuple[Scope, str, bool]:
    text = compact(q)

    def has(*terms: str) -> bool:
        return any(term in text for term in terms)

    domains, topics = taxonomy_labels()
    compare = has("对比", "比较", "两款比", "两个比", "哪个好")
    evidence = has("原始帖子", "原帖", "原话", "证据", "原文", "用户案例")
    trend = has("趋势", "走势", "变化曲线")
    issues = has("问题", "故障", "投诉", "吐槽", "不满")
    listing = has("有哪些", "列出", "捞出", "找出", "主要", "排名")
    category = next((code for word, code in DOMAINS.items() if word in text), None)
    category = next((code for code, label in domains.items() if label != "其他" and label in q), category)
    topic = next((code for word, code in TOPICS.items() if word in text and code in topics), None)
    topic = next((code for code, label in topics.items() if len(label) > 2 and label in q), topic)
    follow = bool(previous) and (
        has(
            "呢",
            "其中",
            "刚才",
            "这些",
            "上面",
            "那些",
            "继续",
            "换成",
            "改成",
            "只看",
            "再看",
            "重新分析",
            "原因呢",
            "环比呢",
            "不限制",
            "不限",
            "所有问题",
            "这两",
            "画",
            "那",
            "再查",
            "全部来源",
            "全部产品",
        )
        or (has("为什么", "为何", "怎么回事") and not explicit.get("product_id") and not explicit.get("product_ids"))
        or compare
        or evidence
        or (not issues and bool(dates or category or topic or trend or explicit.get("product_id")))
        or bool(intent and intent.relation == "follow")
    )
    if (
        intent
        and intent.relation == "new"
        and not has("呢", "其中", "继续", "刚才", "换成", "改成", "只看", "不限制", "再看", "这些", "这两", "画")
        and not compare
        and not evidence
        and issues
    ):
        follow = False
    if reset_requested(q) or (intent and intent.relation == "reset" and not follow):
        follow = False
    scope: Scope = dict(previous.get("scope", {})) if follow else {}
    clear = set(intent.clear if intent else [])
    if has("全部产品", "所有产品", "不限产品"):
        clear.add("products")
    if has("全部来源", "所有来源", "不限来源"):
        clear.add("source")
    if has("全部分类", "所有分类", "不限分类", "所有问题", "全部问题"):
        clear.add("category")
    if has("不限制严重程度", "不限严重", "所有问题", "全部问题", "所有严重程度"):
        clear.add("severity")
    for key, fields in {
        "products": ("product_id", "product_ids"),
        "source": ("source_id",),
        "category": ("category", "topic"),
        "severity": ("severity", "min_severity"),
        "time": DATES,
    }.items():
        if key in clear:
            for field in fields:
                scope.pop(field, None)
    if dates or any(key in explicit for key in DATES) or "time" in clear:
        for field in DATES:
            scope.pop(field, None)
    if intent:
        if not category and not topic:
            category = intent.category
            topic = intent.topic
        if intent.source_id and "source" not in clear:
            scope["source_id"] = intent.source_id
        if intent.min_severity and "severity" not in clear:
            scope["min_severity"] = intent.min_severity
    if "category" not in clear and (category or topic):
        if topic and topic not in topics:
            raise ValueError("未知问题主题")
        category = topic.split(".")[0] if topic else category
        if category not in domains:
            raise ValueError("未知分类")
        scope["category"] = category
        scope.pop("topic", None)
        if topic:
            scope["topic"] = topic
    if "severity" not in clear and has("严重问题", "严重的", "高危", "严重故障", "高严重度", "致命问题", "极严重"):
        scope.pop("severity", None)
        scope["min_severity"] = "CRITICAL" if has("致命问题", "极严重") else "HIGH"
    ids = explicit.get("product_ids") or ([explicit["product_id"]] if explicit.get("product_id") else [])
    if compare and len(ids) == 1 and follow and "products" not in clear:
        other = next((pk for pk in reversed(previous.get("recent", [])) if pk not in ids), None)
        if other:
            ids = [other, *ids]
    if not ids and compare and "products" not in clear:
        ids = previous.get("recent", [])[-2:]
    if not ids and intent and "products" not in clear and not scope.get("product_id"):
        ids = list(dict.fromkeys(intent.product_ids))
    if ids:
        scope.pop("product_id", None)
        scope.pop("product_ids", None)
        scope.update({"product_id": ids[0]} if len(ids) == 1 else {"product_ids": ids})
    scope.update({k: v for k, v in explicit.items() if k not in ("product_id", "product_ids")})
    if dates:
        for key in DATES:
            scope.pop(key, None)
    scope.update(dates)
    action = intent.action if intent else "keep"
    if evidence and follow:
        action = "evidence"
    elif compare and scope.get("product_ids"):
        action = "compare"
    elif trend and not has("情感", "分类趋势", "情绪"):
        action = "issues_and_trend" if listing and issues else "trend"
    elif (
        issues and not evidence and not has("搜索", "查找帖子", "原始数据", "帖子", "评论") and not has("对比", "比较")
    ):
        action = "issues"
    elif has("概况", "概览"):
        action = "overview"
    elif has("产品列表", "有哪些产品"):
        action = "catalog"
    elif follow and action == "keep" and not has("搜索", "查找", "帖子", "评论"):
        action = previous.get("action", "keep")
    if follow and action == "catalog" and scope.get("product_id") and not has("产品列表", "哪些产品"):
        action = previous.get("action", "issues")
    if action == "compare" and not scope.get("product_ids"):
        action = "issues" if scope.get("product_id") else "catalog"
    return scope, action, follow


def remember(
    previous: Scope, scope: Scope, action: str, trace: list[Scope], results: list[Scope], request: str
) -> Scope:
    recent = list(previous.get("recent", []))
    for pk in scope.get("product_ids") or [scope.get("product_id")]:
        if pk:
            recent = [x for x in recent if x != pk] + [pk]
    saved = {k: v for k, v in scope.items() if k in KEYS}
    summary = list(previous.get("summary", []))
    summary.append(
        {
            "scope": saved,
            "action": action,
            "tools": [x["tool"] for x in trace],
            "主要问题": [row.get("topic_code") for item in results for row in item["result"].get("issues", [])[:3]],
            "request": request,
        }
    )
    return {
        "version": "2.1",
        "scope": saved,
        "action": action,
        "recent": recent[-5:],
        "summary": summary[-12:],
        "turns": previous.get("turns", 0) + 1,
        "since": previous.get("since", request),
    }
