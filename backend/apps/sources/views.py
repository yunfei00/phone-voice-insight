from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Prefetch, Q
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from apps.accounts.models import UserRole
from apps.accounts.permissions import IsAdministrator, get_user_role
from apps.collection.models import CollectionSourceLease, CollectionTargetState
from apps.sources.models import FORUM_TARGET_TYPES, DataSource, SourceTarget
from apps.sources.serializers import DataSourceSerializer, SourceTargetSerializer
from apps.sources.services.cleanup import CleanupBlocked, cleanup_preview, execute_cleanup
from apps.sources.services.target_validation import diagnose_dns, validate_source_target


class DataSourceViewSet(ReadOnlyModelViewSet):
    queryset = DataSource.objects.prefetch_related("targets__product")
    serializer_class = DataSourceSerializer
    filterset_fields = ("source_type", "is_active")
    search_fields = ("name", "code")
    ordering_fields = ("name", "created_at")

    def get_queryset(self):  # type: ignore[no-untyped-def]
        if (
            get_user_role(self.request.user) == UserRole.ADMIN
            and self.request.query_params.get("dashboard_scope") != "true"
        ):
            return super().get_queryset()
        targets = SourceTarget.objects.filter(
            Q(product__isnull=True) | Q(product__is_active=True, product__show_in_dashboard=True),
            is_active=True,
        ).select_related("product")
        return DataSource.objects.filter(is_active=True).prefetch_related(Prefetch("targets", queryset=targets))


class SourceTargetViewSet(ModelViewSet):
    queryset = SourceTarget.objects.select_related("product", "source")
    serializer_class = SourceTargetSerializer
    permission_classes = (IsAdministrator,)
    filterset_fields = ("product", "source", "is_active")

    @transaction.atomic
    def perform_create(self, serializer: BaseSerializer[SourceTarget]) -> None:
        target = serializer.save()
        CollectionTargetState.objects.get_or_create(source_target=target)

    @transaction.atomic
    def perform_update(self, serializer: BaseSerializer[SourceTarget]) -> None:
        target = serializer.save()
        CollectionTargetState.objects.get_or_create(source_target=target)

    @action(detail=True, methods=("get",), url_path="network-diagnostics", permission_classes=(IsAdministrator,))
    def network_diagnostics(self, request: Request, pk: str | None = None) -> Response:
        del request, pk
        target = self.get_object()
        if target.source.code != "HONOR_CLUB":
            return Response({"detail": "仅支持荣耀俱乐部入口"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(diagnose_dns("club.honor.com"))

    @action(detail=True, methods=("post",), url_path="validate")
    def validate_target(self, request: Request, pk: str | None = None) -> Response:
        del request, pk
        target = self.get_object()
        if target.target_type in FORUM_TARGET_TYPES and settings.HONOR_SHARED_COLLECTION_AUTHORIZED:
            with transaction.atomic():
                lease, _ = CollectionSourceLease.objects.get_or_create(source=target.source)
                lease = CollectionSourceLease.objects.select_for_update().get(pk=lease.pk)
                now = timezone.now()
                if (lease.owner_task_id or lease.owner_token) and lease.expires_at and lease.expires_at > now:
                    return Response(
                        {"detail": "荣耀来源正在采集; 请待任务结束后测试", "code": "SOURCE_BUSY"},
                        status=status.HTTP_409_CONFLICT,
                    )
                if SourceTarget.objects.filter(
                    source=target.source,
                    target_type__in=FORUM_TARGET_TYPES,
                    validated_at__gt=now - timedelta(seconds=30),
                ).exists():
                    return Response(
                        {"detail": "请间隔至少30秒再测试共享入口", "code": "TEST_COOLDOWN"},
                        status=status.HTTP_409_CONFLICT,
                    )
                result = validate_source_target(target, sample_detail=True)
        else:
            result = validate_source_target(target)
        response_status = status.HTTP_200_OK if result.valid else status.HTTP_422_UNPROCESSABLE_ENTITY
        return Response(
            {
                "valid": result.valid,
                "code": result.code,
                "detail": result.message,
                "report": result.report,
                "target": self.get_serializer(target).data,
            },
            status=response_status,
        )

    @action(detail=True, methods=("get",), url_path="cleanup-preview", permission_classes=(IsAdministrator,))
    def cleanup_preview_action(self, request: Request, pk: str | None = None) -> Response:
        del request, pk
        return Response(cleanup_preview(self.get_object()))

    @action(detail=True, methods=("post",), url_path="cleanup", permission_classes=(IsAdministrator,))
    def cleanup_action(self, request: Request, pk: str | None = None) -> Response:
        del pk
        target = self.get_object()
        expected = f"DELETE {target.id}"
        if request.data.get("confirmation") != expected:
            return Response(
                {"code": "CONFIRMATION_REQUIRED", "detail": f"请输入确认文本: {expected}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            result = execute_cleanup(target.id, request.user)
        except CleanupBlocked as exc:
            return Response({"code": "CLEANUP_BLOCKED", "detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(result)
