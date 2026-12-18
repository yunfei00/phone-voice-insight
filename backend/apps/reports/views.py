# ruff: noqa: RUF001
"""手机用户声音驾驶舱只读 API。"""

from __future__ import annotations

from typing import Any

from celery import current_app
from django.conf import settings
from django.db import connections
from django.db.models import Q
from django.db.utils import DatabaseError
from django.shortcuts import get_object_or_404
from django.utils import timezone
from redis.exceptions import RedisError
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import UserRole
from apps.accounts.permissions import get_user_role
from apps.analysis.models import AnalysisBatch, AnalysisRun, StructuredRunStatus
from apps.collection.models import CollectionSourceLease, CollectionStatus, CollectionTask
from apps.common.views import get_redis_client
from apps.reports.models import AggregateReport
from apps.reports.services import (
    categories,
    comparison,
    issue_detail,
    issue_aspects,
    issue_rows,
    overview,
    product_summaries,
    today_token_usage,
    trends,
    visible_products,
    watchlist,
    watchlist_diagnostics,
)
from apps.reviews.models import GovernanceAIBatch, GovernanceAIReview, GovernanceTask, ReviewQuality


def _params(request: Request) -> dict[str, Any]:
    return {**request.query_params.dict(), "_dashboard_scope": True}


def _safe_response(callback: Any) -> Response:
    try:
        return Response(callback())
    except ValueError as exc:
        return Response({"error_code": "INVALID_FILTER", "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class DashboardOverviewView(APIView):
    def get(self, request: Request) -> Response:
        return _safe_response(
            lambda: {
                **overview(_params(request)),
                "watchlist": watchlist(_params(request)),
                "watch_diagnostics": watchlist_diagnostics(_params(request)),
            }
        )


class DashboardMetricEvidenceView(APIView):
    """Auditable, paginated evidence using exactly the dashboard overview querysets."""

    def get(self, request: Request, metric: str) -> Response:
        from apps.reports.services import (
            accepted_analyses,
            filtered_reviews,
            issue_aspects,
            parse_range,
            valid_feedback_records,
        )

        allowed = {"raw_feedback", "valid_feedback", "ai_analyzed", "explicit_issue_feedback", "watch_issue_count"}
        if metric not in allowed:
            return Response({"message": "未知指标"}, status=status.HTTP_404_NOT_FOUND)

        def result() -> dict[str, Any]:
            params = _params(request)
            _, _, start_day, end_day = parse_range(params)
            page = max(int(params.get("page", "1")), 1)
            page_size = min(max(int(params.get("page_size", "20")), 1), 100)
            offset = (page - 1) * page_size
            if metric == "watch_issue_count":
                diagnostics = watchlist_diagnostics(params)
                rows = diagnostics["watchlist"]
                count = len(rows)
                items = [
                    {
                        "id": row["id"],
                        "title": row["name"],
                        "product": row["product_name"],
                        "source": "",
                        "published_at": None,
                        "source_url": "",
                        "description": "；".join(row["watch_reasons"]) + f"；周期反馈 {row['feedback_count']} 条",
                    }
                    for row in rows[offset : offset + page_size]
                ]
            else:
                if metric == "raw_feedback":
                    qs = filtered_reviews(params)
                elif metric == "valid_feedback":
                    qs = valid_feedback_records(params)
                elif metric == "ai_analyzed":
                    qs = filtered_reviews(params).filter(pk__in=accepted_analyses(params).values("content_id"))
                else:
                    qs = filtered_reviews(params).filter(pk__in=issue_aspects(params).values("analysis__content_id"))
                count = qs.count()
                items = [
                    {
                        "id": row.pk,
                        "title": row.title or (row.content or "")[:60],
                        "product": row.product.name if row.product else "",
                        "source": row.source.name if row.source else "",
                        "published_at": row.published_at or row.collected_at,
                        "source_url": row.source_url,
                        "description": (row.content or "")[:250],
                    }
                    for row in qs.select_related("product", "source").order_by("-collected_at", "-pk")[
                        offset : offset + page_size
                    ]
                ]
            return {
                "metric": metric,
                "count": count,
                "page": page,
                "page_size": page_size,
                "start_date": start_day,
                "end_date": end_day,
                "results": items,
            }

        return _safe_response(result)


class DashboardTrendsView(APIView):
    def get(self, request: Request) -> Response:
        return _safe_response(lambda: {"results": trends(_params(request))})


class DashboardCategoriesView(APIView):
    def get(self, request: Request) -> Response:
        return _safe_response(lambda: {"results": categories(_params(request))})


class DashboardProductsView(APIView):
    def get(self, request: Request) -> Response:
        return _safe_response(lambda: {"results": product_summaries(_params(request))})


class DashboardComparisonView(APIView):
    def get(self, request: Request) -> Response:
        return _safe_response(lambda: comparison(_params(request)))


class DashboardIssueListView(APIView):
    def get(self, request: Request) -> Response:
        def result() -> dict[str, Any]:
            params = _params(request)
            rows = issue_rows(params)
            # Keep the parent-category total on the same distinct-feedback
            # basis as the dashboard category aggregate. Child topic rows may
            # overlap when one feedback contains multiple topics.
            feedback_total = issue_aspects(params).values("analysis__content_id").distinct().count()
            page = max(int(request.query_params.get("page", 1)), 1)
            page_size = min(max(int(request.query_params.get("page_size", 10)), 1), 100)
            start = (page - 1) * page_size
            return {
                "count": len(rows),
                "feedback_total": feedback_total,
                "next": page + 1 if start + page_size < len(rows) else None,
                "previous": page - 1 if page > 1 else None,
                "results": rows[start : start + page_size],
            }

        return _safe_response(result)


class DashboardIssueDetailView(APIView):
    def get(self, request: Request, issue_id: str) -> Response:
        try:
            return Response(issue_detail(issue_id, _params(request)))
        except ValueError as exc:
            return Response({"error_code": "INVALID_FILTER", "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except LookupError as exc:
            return Response({"error_code": "ISSUE_NOT_FOUND", "message": str(exc)}, status=status.HTTP_404_NOT_FOUND)


def _report_payload(report: AggregateReport, *, include_snapshot: bool) -> dict[str, Any]:
    payload = {
        "id": report.id,
        "report_type": report.report_type,
        "title": report.title,
        "product_id": report.product_id,
        "product_name": report.product.name if report.product else "全部产品",
        "source_id": report.source_id,
        "source_name": report.source.name if report.source else "全部来源",
        "period_start": report.period_start,
        "period_end": report.period_end,
        "generated_at": report.generated_at,
        "data_cutoff": report.data_cutoff,
        "status": report.status,
        "error_message": report.error_message,
    }
    if include_snapshot:
        payload["snapshot"] = report.snapshot
    return payload


def _visible_reports():  # type: ignore[no-untyped-def]
    ids = list(visible_products().order_by("id").values_list("id", flat=True))
    # Old all-product snapshots and snapshots with a changed scope may leak hidden products.
    return AggregateReport.objects.select_related("product", "source").filter(
        Q(product_id__in=ids) | Q(product__isnull=True, snapshot__dashboard_product_ids=ids)
    )


class DashboardReportListView(APIView):
    def get(self, request: Request) -> Response:
        queryset = _visible_reports()
        if report_type := request.query_params.get("report_type"):
            queryset = queryset.filter(report_type=report_type)
        if product_id := request.query_params.get("product_id"):
            queryset = queryset.filter(product_id=int(product_id))
        page = max(int(request.query_params.get("page", 1)), 1)
        page_size = min(max(int(request.query_params.get("page_size", 10)), 1), 100)
        start = (page - 1) * page_size
        count = queryset.count()
        return Response(
            {
                "count": count,
                "next": page + 1 if start + page_size < count else None,
                "previous": page - 1 if page > 1 else None,
                "results": [
                    _report_payload(item, include_snapshot=False) for item in queryset[start : start + page_size]
                ],
            }
        )


class DashboardReportGenerateView(APIView):
    """Admin-triggered generation; scheduled Beat jobs remain unchanged."""

    def post(self, request: Request) -> Response:
        if not request.user.is_authenticated or get_user_role(request.user) != UserRole.ADMIN:
            return Response({"message": "仅管理员可以生成报告"}, status=status.HTTP_403_FORBIDDEN)
        report_type = request.data.get("report_type")
        if report_type not in ("DAILY", "WEEKLY"):
            return Response({"message": "报告类型无效"}, status=status.HTTP_400_BAD_REQUEST)
        from apps.reports.tasks import generate_insight_reports

        try:
            task = generate_insight_reports.delay(report_type)
        except Exception:
            return Response({"message": "任务提交失败, 请检查 Celery 服务"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response(
            {"task_id": task.id, "report_type": report_type, "status": "QUEUED"}, status=status.HTTP_202_ACCEPTED
        )


class DashboardReportDetailView(APIView):
    def get(self, _request: Request, report_id: int) -> Response:
        report = get_object_or_404(_visible_reports(), pk=report_id)
        return Response(_report_payload(report, include_snapshot=True))


class SystemResourcesView(APIView):
    """Container-scoped runtime metrics; host-wide usage requires a host agent."""

    def get(self, _request: Request) -> Response:
        import os
        import shutil

        def memory() -> tuple[int, int]:
            values = {}
            with open("/proc/meminfo", encoding="utf-8") as stream:
                for line in stream:
                    key, _, value = line.partition(":")
                    if key in {"MemTotal", "MemAvailable"}:
                        values[key] = int(value.strip().split()[0]) * 1024
            return values.get("MemTotal", 0), values.get("MemAvailable", 0)

        try:
            total, available = memory()
        except (OSError, ValueError):
            total, available = 0, 0
        try:
            disk = shutil.disk_usage("/")
            disk_info = {
                "total": disk.total,
                "used": disk.used,
                "percent": round(disk.used / disk.total * 100, 1) if disk.total else None,
            }
        except OSError:
            disk_info = None
        cpu_count = os.cpu_count() or 1
        try:
            get_loadavg = getattr(os, "getloadavg", None)
            cpu_load = round(get_loadavg()[0] / cpu_count * 100, 1) if get_loadavg else None
        except (OSError, AttributeError):
            cpu_load = None
        from django.contrib.auth import get_user_model
        from django.core.cache import cache

        user_ids = get_user_model().objects.filter(is_active=True).values_list("pk", flat=True)
        online = sum(bool(cache.get(f"presence:user:{user_id}")) for user_id in user_ids)
        return Response(
            {
                "scope": "backend_container",
                "cpu": {"cores": cpu_count, "load_percent": cpu_load, "metric": "1分钟负载/核心数 (非CPU使用率)"},
                "memory": {
                    "total": total,
                    "used": max(0, total - available),
                    "percent": round((total - available) / total * 100, 1) if total else None,
                },
                "disk": disk_info,
                "online": {"count": online, "definition": "最近120秒有活动心跳的独立账号数"},
                "sampled_at": timezone.now().isoformat(),
            }
        )


class DashboardOperationsView(APIView):
    def get(self, request: Request) -> Response:
        role = get_user_role(request.user)
        database_status = "online"
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        except DatabaseError:
            database_status = "offline"

        redis_status = "online"
        beat_status = "unknown"
        try:
            redis_client = get_redis_client()
            if not redis_client.ping():
                redis_status = "offline"
            heartbeat: Any = redis_client.get("pvi:celery-beat-heartbeat")
            if heartbeat:
                heartbeat_at = float(heartbeat)
                beat_status = "online" if timezone.now().timestamp() - heartbeat_at < 180 else "stale"
        except (RedisError, OSError, ValueError):
            redis_status = "offline"

        worker_status = "unknown"
        try:
            # Celery inspect waits for a broadcast reply and can otherwise dominate the
            # monitoring endpoint latency.  A short timeout is sufficient for the local
            # worker health signal; "offline" remains distinct from business data health.
            replies = current_app.control.inspect(timeout=0.2).ping() or {}
            worker_status = "online" if replies else "offline"
        except Exception:  # Celery inspection must never break monitoring API.
            worker_status = "offline"

        active_collections = CollectionTask.objects.filter(
            status__in=(CollectionStatus.PENDING, CollectionStatus.RUNNING, CollectionStatus.PAUSED)
        ).count()
        last_collection = (
            CollectionTask.objects.filter(status=CollectionStatus.SUCCESS).order_by("-finished_at").first()
        )
        last_analysis = (
            AnalysisRun.objects.filter(status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED))
            .order_by("-completed_at")
            .first()
        )
        token_usage = today_token_usage()
        budget = settings.AI_AUTOMATION_DAILY_TOKEN_BUDGET
        summary: dict[str, Any] = {
            "role_scope": "full" if role == UserRole.ADMIN else "summary",
            "business_status": {
                "collection": "running" if active_collections else "idle",
                "data_update": "normal" if last_collection else "no_success_record",
                "ai_automation": "enabled" if settings.AI_AUTOMATION_ENABLED else "disabled",
                "ai_message": "自动分析已启用" if settings.AI_AUTOMATION_ENABLED else "自动分析未启用",
            },
            "system": {
                "backend": "online",
                "database": database_status,
                "redis": redis_status,
                "celery_worker": worker_status,
                "celery_beat": beat_status,
            },
            "latest": {
                "collection_at": last_collection.finished_at if last_collection else None,
                "analysis_at": last_analysis.completed_at if last_analysis else None,
            },
            "ai": {
                "today_tokens": token_usage,
                "daily_budget": budget,
                "budget_ratio": round(token_usage / budget, 4) if budget else None,
                "budget_exhausted": bool(budget and token_usage >= budget),
            },
        }
        if role != UserRole.ADMIN:
            return Response(summary)

        summary.update(
            {
                "collection": {
                    "running": CollectionTask.objects.filter(status=CollectionStatus.RUNNING).count(),
                    "waiting": CollectionTask.objects.filter(status=CollectionStatus.PENDING).count(),
                    "recent_success": CollectionTask.objects.filter(status=CollectionStatus.SUCCESS).count(),
                    "recent_failed": CollectionTask.objects.filter(status=CollectionStatus.FAILED).count(),
                    "active_leases": CollectionSourceLease.objects.filter(expires_at__gt=timezone.now()).count(),
                },
                "governance": {
                    "pending": GovernanceTask.objects.filter(status=GovernanceTask.Status.PENDING).count(),
                    "running": GovernanceTask.objects.filter(status=GovernanceTask.Status.RUNNING).count(),
                    "eligible": ReviewQuality.objects.filter(eligible_for_ai=True).count(),
                    "rejected": GovernanceAIReview.objects.filter(status=GovernanceAIReview.Status.REJECTED).count(),
                    "uncertain": GovernanceAIReview.objects.filter(status=GovernanceAIReview.Status.UNCERTAIN).count(),
                    "errors": GovernanceAIReview.objects.filter(status=GovernanceAIReview.Status.ERROR).count(),
                },
                "analysis": {
                    "running_batches": AnalysisBatch.objects.filter(status="RUNNING").count(),
                    "ai_governance_running": GovernanceAIBatch.objects.filter(
                        status=GovernanceAIBatch.Status.RUNNING
                    ).count(),
                    "successful": AnalysisRun.objects.filter(
                        status__in=(StructuredRunStatus.SUCCEEDED, StructuredRunStatus.REVIEW_REQUIRED)
                    ).count(),
                    "failed": AnalysisRun.objects.filter(status=StructuredRunStatus.FAILED).count(),
                },
            }
        )
        from apps.assistant.models import AssistantMessage, MessageRole, MessageStatus

        assistant_messages = AssistantMessage.objects.filter(role=MessageRole.ASSISTANT)
        summary["assistant"] = {
            "running": assistant_messages.filter(status=MessageStatus.RUNNING).count(),
            "completed": assistant_messages.filter(status=MessageStatus.COMPLETED).count(),
            "failed": assistant_messages.filter(status=MessageStatus.FAILED).count(),
            "cancelled": assistant_messages.filter(status=MessageStatus.CANCELLED).count(),
        }
        return Response(summary)
