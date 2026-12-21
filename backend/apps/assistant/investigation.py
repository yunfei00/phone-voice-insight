# ruff: noqa: RUF001
"""Read-only, result-driven investigation. Each round uses validated earlier results."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

from apps.assistant.tools import TOOL_MODELS

Row = dict[str, Any]
Plan = tuple[str, Row]
TREND = "get_issue_trends"
STATS = "get_issue_statistics"
COVERAGE = "get_product_overview"
EVIDENCE = "get_matching_evidence"
MAX_CALLS = 8
MAX_ROUNDS = 4


class InconsistentResult(ValueError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise InconsistentResult(message)


def count(value: Any) -> int:
    require(type(value) is int and value >= 0, "反馈数量缺失或无效")
    return int(value)


def validate(name: str, args: Row, result: Row) -> None:
    meta = result.get("meta", {})
    for key in ("start_date", "end_date"):
        if args.get(key):
            require(str(meta.get(key)) == str(args[key]), "返回日期与查询范围不一致")
    if name in (STATS, TREND, "get_feedback_trends") and args.get("min_severity"):
        require(meta.get("min_severity") == args["min_severity"], "严重程度不一致")
    if name in (STATS, EVIDENCE):
        rows = result.get("issues" if name == STATS else "feedback")
        require(isinstance(rows, list), "缺少问题或证据结果")
        for row in rows or []:
            if args.get("product_id"):
                require(row.get("product_id") == int(args["product_id"]), "返回了其他产品的数据")
            if name == STATS:
                count(row.get("feedback_count"))
                for key, field in (("category", "category"), ("topic", "topic_code"), ("severity", "severity")):
                    if args.get(key):
                        require(row.get(field) == args[key], "问题筛选条件不一致")
                if args.get("min_severity"):
                    allowed = ("HIGH", "CRITICAL") if args["min_severity"] == "HIGH" else ("CRITICAL",)
                    require(row.get("severity") in allowed, "问题严重程度不一致")
            else:
                require(bool(row.get("id") and (row.get("content") or row.get("title"))), "原始证据无法追溯")
    if name == COVERAGE:
        overview = result.get("overview", {})
        for field in ("raw_feedback", "valid_feedback", "ai_analyzed", "explicit_issue_feedback"):
            count(overview.get(field))
        require(overview["explicit_issue_feedback"] <= overview["ai_analyzed"], "问题数超过已分析反馈数")
    if name == "compare_products":
        require({row["product_id"] for row in result.get("products", [])} == set(args["product_ids"]), "对比产品不一致")
    if name in (TREND, "get_feedback_trends"):
        rows = result.get("trends") or []
        chart = result.get("chart") or {}
        start = date.fromisoformat(meta["start_date"])
        end = date.fromisoformat(meta["end_date"])
        require(len(rows) == (end - start).days + 1, "趋势日期不完整")
        days = [(start + timedelta(days=i)).isoformat() for i in range(len(rows))]
        require(days == [row["date"] for row in rows] == chart.get("x_axis", {}).get("data"), "趋势日期不一致")
        series = [[count(row["explicit_issues"]) for row in rows]]
        if not args.get("min_severity"):
            series.insert(0, [count(row["valid_feedback"]) for row in rows])
        require(series == [s["data"] for s in chart.get("series", [])], "趋势图与统计数据不一致")


def previous_period(scope: Row) -> Row | None:
    if not scope.get("start_date") or not scope.get("end_date"):
        return None
    start = date.fromisoformat(str(scope["start_date"]))
    end = date.fromisoformat(str(scope["end_date"]))
    length = (end - start).days + 1
    if length < 1 or start.toordinal() <= length:
        return None
    return {
        **scope,
        "start_date": (start - timedelta(days=length)).isoformat(),
        "end_date": (start - timedelta(days=1)).isoformat(),
    }


def scoped(name: str, scope: Row) -> Plan:
    return name, {k: v for k, v in scope.items() if k in TOOL_MODELS[name].model_fields}


class Investigation:
    def __init__(
        self, question: str, scope: Row, plans: list[Plan], periods: list[Row], follow: bool, strategy: str = "none"
    ) -> None:
        self.scope = scope
        self.previous = previous_period(scope)
        self.round = 1
        self.notes: list[str] = []
        self.facts: list[str] = []
        self.results: dict[tuple[str, bool], Row] = {}
        self.targets: list[Row] = []
        single = bool(scope.get("product_id")) and not periods and not scope.get("product_ids")
        change = strategy == "change" or any(
            word in question
            for word in (
                "增长",
                "变多",
                "越来越多",
                "增加",
                "下降",
                "减少",
                "环比",
                "上涨",
                "激增",
                "上升",
                "变少",
                "增多",
                "暴增",
            )
        )
        why = strategy == "causes" or any(
            word in question for word in ("为什么", "原因", "分析一下", "怎么回事", "为何", "归因")
        )
        issue = strategy != "none" or (
            any(word in question for word in ("问题", "投诉", "故障", "吐槽")) or bool(scope.get("category")) or follow
        )
        if any(word in question for word in ("情感", "销量", "帖子量", "采集量", "情绪", "分类趋势")):
            single = False
        self.growth = single and issue and change
        self.deep = (
            single
            and issue
            and (
                self.growth
                or why
                or ("问题" in question and any(word in question for word in ("案例", "原话", "证据", "原帖")))
            )
        )
        self.plans = plans
        self.last_round = 0
        if self.deep:
            self.plans = (
                [scoped(TREND, scope)] if self.growth or "趋势" in question else [scoped(STATS, {**scope, "limit": 50})]
            )
            if self.growth and not self.previous:
                self.notes.append("未指定完整比较区间，无法计算环比。")

    def record(self, name: str, args: Row, result: Row) -> None:
        try:
            validate(name, args, result)
        except (KeyError, TypeError, IndexError, ValueError) as exc:
            if isinstance(exc, InconsistentResult):
                raise
            raise InconsistentResult("工具数据格式异常") from exc
        self.last_round = self.round
        if not self.deep:
            return
        prior = bool(self.previous and args.get("end_date") == self.previous["end_date"])
        self.results[name, prior] = result
        if name == COVERAGE:
            data = result["overview"]
            label = "上期" if prior else "本期"
            start = result["meta"]["start_date"]
            end = result["meta"]["end_date"]
            analyzed = data["ai_analyzed"]
            valid = data["valid_feedback"]
            n = data["explicit_issue_feedback"]
            self.facts.append(
                f"{label}（{start} 至 {end}）"
                f"原始反馈 {data['raw_feedback']} 条，有效 {valid} 条，已分析 {analyzed} 条，匹配问题反馈 {n} 条。"
            )
            if analyzed:
                self.facts.append(f"{label}匹配问题占已分析反馈的 {n / analyzed:.1%}。")
            if not analyzed:
                self.notes.append(f"{label}没有符合统计口径的已分析反馈，无法判断实际问题规模。")
            elif analyzed < valid:
                self.notes.append(f"{label}分析覆盖率为 {analyzed / valid:.1%}，未分析的反馈不能视为没有问题。")
            if analyzed > valid:
                self.notes.append(f"{label}已分析数超过有效反馈数，需核对统计口径。")
        if name == EVIDENCE and result["feedback"]:
            row = result["feedback"][0]
            excerpt = " ".join(str(row.get("content") or row.get("title")).split())[:120]
            self.facts.append(f"原始反馈 #{row['id']} 摘录：{excerpt}")
        if name == EVIDENCE and not result["feedback"]:
            self.notes.append("未查到可追溯的匹配原文。")

    def advance(self) -> list[Plan]:
        if not self.deep or self.round >= MAX_ROUNDS:
            return []
        self.round += 1
        if self.round == 2:
            calls = [scoped(COVERAGE, self.scope)]
            if self.growth and self.previous:
                calls.append(scoped(COVERAGE, self.previous))
            return calls
        current = self.results[COVERAGE, False]["overview"]
        prior = self.results.get((COVERAGE, True), {}).get("overview")
        if self.round == 3:
            n = current["explicit_issue_feedback"]
            if (TREND, False) in self.results:
                require(
                    sum(r["explicit_issues"] for r in self.results[TREND, False]["trends"]) == n,
                    "趋势与去重问题总数不一致",
                )
            if prior and prior["ai_analyzed"] and current["ai_analyzed"]:
                old = prior["explicit_issue_feedback"]
                delta = n - old
                change = f"{delta / old:+.1%}" if old else "上期为零，无法计算增长率"
                self.facts.append(
                    f"问题反馈量变化 {delta:+d} 条（{change}），"
                    f"占已分析反馈比例从 {old / prior['ai_analyzed']:.1%} 变为 {n / current['ai_analyzed']:.1%}。"
                )
                if delta > 0 and n * prior["ai_analyzed"] <= old * current["ai_analyzed"]:
                    self.notes.append("反馈量增加，但占已分析反馈的比例没有上升。请结合样本规模变化判断。")
                if delta <= 0:
                    self.notes.append("本期问题量未增长，不能据此认定问题增多。")
            elif self.growth:
                self.notes.append("缺少可比较的两期样本，无法判断增减。")
            if (TREND, False) in self.results and n:
                peak = max(self.results[TREND, False]["trends"], key=lambda r: r["explicit_issues"])
                self.facts.append(f"本期单日峰值为 {peak['explicit_issues']} 条，首次出现在 {peak['date']}。")
            if not n:
                if (STATS, False) in self.results:
                    require(not self.results[STATS, False]["issues"], "问题列表与汇总不一致")
                self.notes.append("本期未查到匹配问题，无法提供相关案例。")
                return []
            calls = []
            if (STATS, False) not in self.results:
                calls.append(scoped(STATS, {**self.scope, "limit": 50}))
            if prior and prior["ai_analyzed"] and self.previous:
                calls.append(scoped(STATS, {**self.previous, "limit": 50}))
            if calls:
                return calls
            self.round += 1
        stats = self.results[STATS, False]
        before = self.results.get((STATS, True))
        old_counts = {r["topic_code"]: r["feedback_count"] for r in before["issues"]} if before else {}
        truncated = any(item and item["meta"]["total_issue_count"] > len(item["issues"]) for item in (stats, before))
        if truncated:
            self.notes.append("主题列表有截断，只列本期高频主题，不推算缺失主题的增量。")
        compare = bool(before and not truncated)

        def score(row: Row) -> int:
            return int(row["feedback_count"]) - (int(old_counts.get(row["topic_code"], 0)) if compare else 0)

        require(bool(stats["issues"]), "汇总有问题反馈但未查到对应主题")
        for item, overview in ((stats, current), (before, prior)):
            if item and overview:
                counts = [r["feedback_count"] for r in item["issues"]]
                total = overview["explicit_issue_feedback"]
                require(max(counts, default=0) <= total, "单个主题数量超过去重问题总数")
                if item["meta"]["total_issue_count"] == len(counts):
                    require(sum(counts) >= total, "主题数量与去重问题总数不一致")
        declining = bool(compare and prior and current["explicit_issue_feedback"] < prior["explicit_issue_feedback"])
        if declining and before:
            current_counts = {r["topic_code"]: r["feedback_count"] for r in stats["issues"]}
            reductions = sorted(
                before["issues"], key=lambda row: current_counts.get(row["topic_code"], 0) - row["feedback_count"]
            )
            for old_row in reductions[:2]:
                remaining = current_counts.get(old_row["topic_code"], 0)
                if not remaining:
                    self.facts.append(f"{old_row['name']}：上期 {old_row['feedback_count']} 条，本期无匹配反馈。")
        self.targets = sorted(stats["issues"], key=score, reverse=not declining)[:2]
        evidence = []
        for row in self.targets:
            diff = f"，较上期 {score(row):+d} 条" if compare else ""
            self.facts.append(f"{row['name']}：本期 {row['feedback_count']} 条{diff}。")
            evidence.append(scoped(EVIDENCE, {**self.scope, "topic": row["topic_code"], "limit": 3}))
        return evidence

    def calls(self) -> Iterator[Plan]:
        queue = self.plans
        seen: set[str] = set()
        while queue:
            for name, args in queue:
                key = json.dumps([name, args], sort_keys=True, default=str)
                if key in seen:
                    continue
                require(len(seen) < MAX_CALLS, "已达到本次查询上限，请缩小查询范围")
                seen.add(key)
                yield name, args
            queue = self.advance()

    def answer(self, analysis: str) -> str:
        summary = "### 核实结果\n" + "\n".join("- " + line for line in self.facts)
        if self.notes:
            summary += "\n\n### 数据限制\n" + "\n".join("- " + line for line in dict.fromkeys(self.notes))
        summary += "\n\n同一反馈可能涉及多个主题。反馈占比不代表设备故障率，用户描述不能单独证明原因。"
        # Only allow qualitative suggestions here. Quantities and citations are rendered from tool records.
        if (
            self.targets
            and analysis.strip()
            and not re.search(
                r'[0-9０-９%％“”「」"《》]|https?://|用户原话|已证实|根因是|增长|下降|上涨|增多|减少', analysis
            )
        ):
            summary += "\n\n### 排查建议\n" + analysis.strip()
        return summary
