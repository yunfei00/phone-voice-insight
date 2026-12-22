from __future__ import annotations

# ruff: noqa: RUF001
import json
from collections.abc import Iterator
from typing import Any, cast

import httpx
from ai.providers.base import AIProviderError
from django.conf import settings
from django.contrib.auth.models import User as DjangoUser
from django.core.cache import cache
from django.db.models import Count, Max
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response

from apps.accounts.permissions import CanUseAssistant, IsAdministrator
from apps.analysis.models import StructuredPoolMember
from apps.analysis.services.model_pool import member_status_rows
from apps.assistant import benchmark
from apps.assistant.model_pool import configured_pool, pool_status, save_pool
from apps.assistant.models import (
    AIModelService,
    AssistantBenchmark,
    AssistantConversation,
    AssistantMessage,
    AssistantModelProfile,
    AssistantModelSelection,
    ConversationStatus,
    MessageStatus,
    RagDocument,
    RagIndexRun,
    RagIndexRunStatus,
)
from apps.assistant.orchestrator import AssistantOrchestrator, prepare_chat, settings_from_profile
from apps.assistant.providers import AssistantProviderClient
from apps.assistant.renderers import EventStreamRenderer
from apps.assistant.security import validate_ai_endpoint
from apps.assistant.serializers import (
    AssistantChatRequestSerializer,
    AssistantConversationSerializer,
    AssistantMessageSerializer,
    AssistantModelProfileSerializer,
)
from apps.assistant.service_catalog import AIModelServiceSerializer, BatchImportSerializer, import_models
from apps.assistant.tasks import run_rag_backfill
from apps.assistant.throttles import AssistantChatThrottle
from apps.products.models import Product
from apps.reviews.models import RecordType, ReviewRecord


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


class RagSyncSerializer(serializers.Serializer):
    batch_size = serializers.IntegerField(default=100, min_value=1, max_value=500)


class AssistantModelProfileViewSet(viewsets.ModelViewSet):
    serializer_class = AssistantModelProfileSerializer
    permission_classes = (IsAdministrator,)

    def get_queryset(self):  # type: ignore[no-untyped-def]
        return AssistantModelProfile.objects.select_related("service")

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:  # noqa: ARG002
        profiles = self.get_queryset()
        selection = AssistantModelSelection.objects.filter(slot="assistant").first()
        return Response(
            {
                "results": self.get_serializer(profiles, many=True).data,
                "assistant_model_id": selection.profile_id if selection else None,
                "assistant_models": pool_status(),
                "structured_models": member_status_rows(),
                "structured_model_id": AssistantModelSelection.objects.filter(slot="structured")
                .values_list("profile_id", flat=True)
                .first(),
            }
        )

    @action(detail=False, methods=("get", "post"), url_path="services")
    def services(self, request: Request) -> Response:
        if request.method == "GET":
            return Response(AIModelServiceSerializer(AIModelService.objects.all(), many=True).data)
        serializer = AIModelServiceSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=("patch", "delete"), url_path=r"services/(?P<service_id>\d+)")
    def service_detail(self, request: Request, service_id: str) -> Response:
        service = get_object_or_404(AIModelService, pk=service_id)
        if request.method == "DELETE":
            if service.profiles.exists():
                return Response({"detail": "请先移除该服务下的模型。"}, status=status.HTTP_409_CONFLICT)
            service.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        serializer = AIModelServiceSerializer(service, data=request.data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    @action(detail=False, methods=("post",), url_path=r"services/(?P<service_id>\d+)/import-models")
    def service_import(self, request: Request, service_id: str) -> Response:
        service = get_object_or_404(AIModelService, pk=service_id)
        serializer = BatchImportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        created, skipped = import_models(service.pk, serializer.validated_data["models"])
        return Response(
            {"created": self.get_serializer(created, many=True).data, "skipped": skipped},
            status=status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=("get",), url_path=r"services/(?P<service_id>\d+)/available-models")
    def service_available_models(self, request: Request, service_id: str) -> Response:  # noqa: ARG002
        service = get_object_or_404(AIModelService, pk=service_id)
        if service.provider not in {"ollama", "openai_compatible"}:
            return Response({"detail": "当前服务类型不支持自动获取列表。"}, status=400)
        try:
            base_url = validate_ai_endpoint(service.base_url, provider=service.provider)
            if service.provider == "ollama":
                root = base_url[:-3] if base_url.endswith("/v1") else base_url
                endpoint = f"{root}/api/tags"
                headers: dict[str, str] = {}
                list_key, name_key = "models", "name"
            else:
                endpoint = f"{base_url}/models" if base_url.endswith("/v1") else f"{base_url}/v1/models"
                headers = {"Authorization": f"Bearer {service.get_api_key()}"}
                list_key, name_key = "data", "id"
            response = httpx.get(endpoint, headers=headers, timeout=10, follow_redirects=False, trust_env=False)
            response.raise_for_status()
            payload = response.json()
            models = sorted(
                {
                    item[name_key]
                    for item in payload.get(list_key, [])
                    if isinstance(item, dict) and isinstance(item.get(name_key), str) and item[name_key]
                }
            )
        except httpx.HTTPStatusError as exc:
            return Response(
                {"detail": f"获取模型列表失败：服务返回 HTTP {exc.response.status_code}。可手动输入模型名称。"},
                status=502,
            )
        except httpx.RequestError:
            return Response({"detail": "无法连接模型列表接口，请检查后端到服务器的网络。"}, status=502)
        except (ValueError, TypeError, KeyError, AttributeError):
            return Response({"detail": "模型列表响应格式无效，可手动输入模型名称。"}, status=502)
        return Response({"models": models})

    @action(detail=True, methods=("post",), url_path="duplicate")
    def duplicate(self, request: Request, pk: str | None = None) -> Response:  # noqa: ARG002
        source = self.get_object()
        data = request.data.copy()
        data["provider"] = source.provider
        data["base_url"] = source.base_url
        if not data.get("api_key") and source.api_key_ciphertext:
            data["api_key"] = source.get_api_key()
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        profile = serializer.save()
        return Response(self.get_serializer(profile).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=("post",), url_path="select-assistant")
    def select_assistant(self, request: Request) -> Response:
        raw = request.data.get("models")
        if raw is None:
            raw = [{"model_id": request.data.get("model_id"), "priority": 100}]
        if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
            return Response({"detail": "请选择1至32个模型。"}, status=status.HTTP_400_BAD_REQUEST)
        configs: dict[int, int] = {}
        for item in raw:
            if not isinstance(item, dict):
                return Response({"detail": "模型配置无效。"}, status=status.HTTP_400_BAD_REQUEST)
            model_id = item.get("model_id")
            priority = item.get("priority", 100)
            if (
                type(model_id) is not int
                or model_id <= 0
                or model_id in configs
                or type(priority) is not int
                or not 1 <= priority <= 1000
            ):
                return Response({"detail": "模型重复或优先级无效。"}, status=status.HTTP_400_BAD_REQUEST)
            configs[model_id] = priority
        if self.get_queryset().filter(pk__in=configs).count() != len(configs):
            return Response({"detail": "模型不存在。"}, status=status.HTTP_400_BAD_REQUEST)
        first_id = save_pool(configs)
        return Response({"assistant_model_id": first_id, "assistant_models": pool_status()})

    @action(detail=False, methods=("post",), url_path="select-structured")
    def select_structured(self, request: Request) -> Response:
        raw = request.data.get("models")
        if raw is None:
            raw = [{"model_id": request.data.get("model_id")}]
        if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
            return Response({"detail": "请选择1至32个已保存模型。"}, status=status.HTTP_400_BAD_REQUEST)
        configs: dict[int, dict[str, int]] = {}
        for item in raw:
            if not isinstance(item, dict):
                return Response({"detail": "模型配置不正确。"}, status=status.HTTP_400_BAD_REQUEST)
            model_id = item.get("model_id")
            concurrency = item.get("concurrency", 1)
            rpm = item.get("requests_per_minute", 10)
            priority = item.get("priority", 100)
            if (
                type(model_id) is not int
                or model_id <= 0
                or model_id in configs
                or type(concurrency) is not int
                or not 1 <= concurrency <= 8
                or type(rpm) is not int
                or not 1 <= rpm <= 120
                or type(priority) is not int
                or not 1 <= priority <= 1000
            ):
                return Response(
                    {"detail": "模型重复或并发、限流、优先级参数无效。"}, status=status.HTTP_400_BAD_REQUEST
                )
            configs[model_id] = {"concurrency": concurrency, "requests_per_minute": rpm, "priority": priority}
        if sum(item["concurrency"] for item in configs.values()) > 32:
            return Response({"detail": "总并发不能超过32。"}, status=status.HTTP_400_BAD_REQUEST)
        if self.get_queryset().filter(pk__in=configs).count() != len(configs):
            return Response({"detail": "模型不存在。"}, status=status.HTTP_400_BAD_REQUEST)
        from django.db import transaction

        with transaction.atomic():
            # Preserve disabled members for historical attribution.
            StructuredPoolMember.objects.exclude(profile_id__in=configs).update(enabled=False)
            for model_id, config in configs.items():
                StructuredPoolMember.objects.update_or_create(profile_id=model_id, defaults={**config, "enabled": True})
            first_id = next(iter(configs))
            AssistantModelSelection.objects.update_or_create(slot="structured", defaults={"profile_id": first_id})
            AssistantModelSelection.objects.get_or_create(slot="structured-pool")
        return Response({"structured_model_id": first_id, "structured_models": member_status_rows()})

    @action(detail=True, methods=("post",))
    def test(self, request: Request, pk: str | None = None) -> Response:  # noqa: ARG002
        profile = self.get_object()
        try:
            result = AssistantProviderClient(settings_from_profile(profile)).check_connectivity()
        except AIProviderError as exc:
            return Response(
                {"status": "error", "error_code": exc.code, "detail": exc.safe_message},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(result)

    @action(detail=False, methods=("post",), url_path="discover-models")
    def discover_models(self, request: Request) -> Response:
        provider = request.data.get("provider")
        if provider not in {"ollama", "openai_compatible"}:
            return Response({"detail": "不支持的服务类型。"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            base_url = validate_ai_endpoint(str(request.data.get("base_url", "")), provider=provider)
            if provider == "ollama":
                root = base_url[:-3] if base_url.endswith("/v1") else base_url
                endpoint = f"{root}/api/tags"
                headers: dict[str, str] = {}
            else:
                key = str(request.data.get("api_key", "")).strip()
                if not key:
                    return Response({"detail": "请提供 API Key 或选择已有配置。"}, status=status.HTTP_400_BAD_REQUEST)
                root = base_url.rstrip("/")
                endpoint = f"{root}/models" if root.endswith("/v1") else f"{root}/v1/models"
                headers = {"Authorization": f"Bearer {key}"}
            response = httpx.get(endpoint, headers=headers, timeout=10, follow_redirects=False, trust_env=False)
            response.raise_for_status()
            payload = response.json()
            entries = payload.get("models", []) if provider == "ollama" else payload.get("data", [])
            models = sorted(
                {
                    value
                    for item in entries
                    if isinstance(item, dict)
                    for value in [item.get("name") if provider == "ollama" else item.get("id")]
                    if isinstance(value, str) and value
                }
            )
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            return Response(
                {"detail": "获取模型列表失败，请检查服务商接口或手动输入。"}, status=status.HTTP_502_BAD_GATEWAY
            )
        return Response({"models": models})

    @action(detail=True, methods=("get",), url_path="available-models")
    def available_models(self, request: Request, pk: str | None = None) -> Response:  # noqa: ARG002
        profile = self.get_object()
        if profile.provider not in {"ollama", "openai_compatible"}:
            return Response({"detail": "当前服务类型不支持模型列表发现。"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            base_url = validate_ai_endpoint(profile.base_url, provider=profile.provider)
            if profile.provider == "ollama":
                root = base_url[:-3] if base_url.endswith("/v1") else base_url
                endpoint = f"{root}/api/tags"
                headers: dict[str, str] = {}
            else:
                endpoint = (
                    f"{base_url.rstrip('/')}/models"
                    if base_url.rstrip("/").endswith("/v1")
                    else f"{base_url.rstrip('/')}/v1/models"
                )
                headers = {"Authorization": f"Bearer {profile.get_api_key()}"}
            response = httpx.get(endpoint, headers=headers, timeout=10, follow_redirects=False, trust_env=False)
            response.raise_for_status()
            payload = response.json()
            entries = payload.get("models", []) if profile.provider == "ollama" else payload.get("data", [])
            models = sorted(
                {
                    value
                    for item in entries
                    if isinstance(item, dict)
                    for value in [item.get("name") if profile.provider == "ollama" else item.get("id")]
                    if isinstance(value, str) and value
                }
            )
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            return Response(
                {"detail": "获取模型列表失败；服务商可能不支持此接口，请手动输入模型名称。"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"models": models})

    @action(detail=True, methods=("get",), url_path="ollama-models")
    def ollama_models(self, request: Request, pk: str | None = None) -> Response:  # noqa: ARG002
        profile = self.get_object()
        if profile.provider != "ollama":
            return Response({"detail": "该配置不是 Ollama 模型。"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            base_url = validate_ai_endpoint(profile.base_url, provider="ollama")
            root = base_url[:-3] if base_url.endswith("/v1") else base_url
            response = httpx.get(f"{root}/api/tags", timeout=8, follow_redirects=False, trust_env=False)
            response.raise_for_status()
            payload = response.json()
            models = sorted(
                {
                    item["name"]
                    for item in payload.get("models", [])
                    if isinstance(item, dict) and isinstance(item.get("name"), str)
                }
            )
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            return Response({"detail": "无法读取 Ollama 模型，请检查服务地址。"}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({"models": models})


class RagIndexViewSet(viewsets.ViewSet):
    """Read index health; only administrators may start a historical backfill."""

    permission_classes = (IsAdministrator,)

    def list(self, request: Request) -> Response:  # noqa: ARG002
        counts = {
            row["status"]: row["count"] for row in RagDocument.objects.values("status").annotate(count=Count("id"))
        }
        latest = RagDocument.objects.aggregate(value=Max("indexed_at"))["value"]
        thread_count = ReviewRecord.objects.filter(record_type=RecordType.THREAD).count()
        return Response(
            {
                "enabled": settings.RAG_INDEXING_ENABLED,
                "embedding_provider": settings.RAG_EMBEDDING_PROVIDER,
                "embedding_model": settings.RAG_EMBEDDING_MODEL,
                "thread_count": thread_count,
                "document_count": sum(counts.values()),
                "pending_count": max(thread_count - sum(counts.values()), 0),
                "status_counts": counts,
                "failed_count": counts.get("FAILED", 0),
                "last_synced_at": latest,
            }
        )

    @action(detail=False, methods=("post",), permission_classes=(IsAdministrator,))
    def sync(self, request: Request) -> Response:
        active = RagIndexRun.objects.filter(status__in=(RagIndexRunStatus.PENDING, RagIndexRunStatus.RUNNING)).first()
        if active:
            return Response({"detail": "已有索引任务正在执行", "run_id": active.id}, status=status.HTTP_409_CONFLICT)
        batch_size_serializer = RagSyncSerializer(data=request.data)
        batch_size_serializer.is_valid(raise_exception=True)
        run = RagIndexRun.objects.create(
            requested_count=ReviewRecord.objects.filter(record_type=RecordType.THREAD).count()
        )
        try:
            run_rag_backfill.delay(run.id, batch_size_serializer.validated_data["batch_size"])
        except Exception as exc:
            run.status = RagIndexRunStatus.FAILED
            run.error_message = "索引任务提交失败"
            run.finished_at = timezone.now()
            run.save()
            raise serializers.ValidationError("索引任务提交失败，请检查 Celery 服务。") from exc
        return Response({"run_id": run.id, "status": run.status}, status=status.HTTP_202_ACCEPTED)


class AssistantConversationViewSet(viewsets.ModelViewSet):
    serializer_class = AssistantConversationSerializer
    permission_classes = (CanUseAssistant,)

    def get_queryset(self):  # type: ignore[no-untyped-def]
        return (
            AssistantConversation.objects.filter(user=cast(DjangoUser, self.request.user), benchmark__isnull=True)
            .select_related("model_profile")
            .annotate(message_count=Count("messages"))
            .order_by("-last_message_at", "-updated_at")
        )

    @action(detail=True, methods=("post",))
    def rate(self, request: Request, pk: str | None = None) -> Response:  # noqa: ARG002
        key = serializers.UUIDField().run_validation(request.data.get("message"))
        message = get_object_or_404(
            self.get_object().messages, pk=key, role="ASSISTANT", status=MessageStatus.COMPLETED
        )
        value = request.data.get("value")
        reason = request.data.get("reason", "")
        if value not in ("up", "down", "clear") or (value == "down" and reason not in benchmark.REASONS):
            raise serializers.ValidationError("请选择评价和原因。")
        message.rating = {} if value == "clear" else {"value": value, "reason": reason if value == "down" else ""}
        message.save(update_fields=["rating", "updated_at"])
        return Response(message.rating)

    @action(detail=False, methods=("get", "post"), permission_classes=(IsAdministrator,))
    def evaluations(self, request: Request) -> Response:
        user = cast(DjangoUser, request.user)
        runs = AssistantBenchmark.objects.filter(user=user)
        profiles = [p for _, p in configured_pool() if p.available]
        if request.method == "GET" and not request.query_params.get("id"):
            ratings = (
                AssistantMessage.objects.filter(conversation__user=user, role="ASSISTANT")
                .exclude(rating={})
                .values("rating")
                .annotate(count=Count("pk"))
            )
            return Response(
                {
                    "models": [{"id": p.pk, "name": p.name, "model": p.model} for p in profiles],
                    "products": list(Product.objects.filter(is_active=True).values("id", "name")),
                    "runs": [benchmark.summary(r) for r in runs.order_by("-created_at")[:20]],
                    "ratings": list(ratings),
                }
            )
        if request.method == "POST" and request.data.get("op") == "create":
            ids = serializers.ListField(
                child=serializers.IntegerField(min_value=1), min_length=2, max_length=2
            ).run_validation(request.data.get("products"))
            products = Product.objects.filter(is_active=True).in_bulk(ids)
            profile = next((p for p in profiles if p.pk == request.data.get("profile")), None)
            size = request.data.get("size")
            if len(products) != 2 or not profile or size not in (5, 100):
                raise serializers.ValidationError("请选择有效的模型和两款不同产品。")
            cases = benchmark.suite(products[ids[0]], products[ids[1]])
            if size == 5:
                cases = [cases[i] for i in (0, 1, 30, 37, 38)]
            run = runs.create(user=user, profile=profile, model=profile.model, cases=cases)
        else:
            key = serializers.UUIDField().run_validation(request.query_params.get("id") or request.data.get("id"))
            run = get_object_or_404(runs, pk=key)
            if request.method == "POST":
                if request.data.get("op") != "step":
                    raise serializers.ValidationError("操作无效")
                benchmark.step(run, serializers.IntegerField(min_value=0).run_validation(request.data.get("index")))
                run.refresh_from_db()
        return Response({**benchmark.summary(run), "cases": run.cases, "results": run.results})

    @action(detail=True, methods=("get",))
    def messages(self, request: Request, pk: str | None = None) -> Response:  # noqa: ARG002
        conversation = self.get_object()
        rows = conversation.messages.order_by("created_at")[: settings.ASSISTANT_MAX_MESSAGES_PER_CONVERSATION]
        return Response({"results": AssistantMessageSerializer(rows, many=True).data})

    @action(
        detail=True,
        methods=("post",),
        throttle_classes=(AssistantChatThrottle,),
        renderer_classes=(EventStreamRenderer, JSONRenderer),
    )
    def chat(self, request: Request, pk: str | None = None) -> Response | StreamingHttpResponse:  # noqa: ARG002
        conversation = self.get_object()
        serializer = AssistantChatRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        existing = AssistantMessage.objects.filter(conversation=conversation, request_id=payload["request_id"]).first()
        if existing:
            if existing.status == MessageStatus.COMPLETED:
                return _stream_replay(existing)
            return Response(
                {
                    "detail": "该请求已提交，当前状态不允许重复执行。",
                    "message_id": existing.id,
                    "status": existing.status,
                },
                status=status.HTTP_409_CONFLICT,
            )
        lock_key = f"assistant:user:{request.user.pk}:active"
        if not cache.add(lock_key, str(payload["request_id"]), timeout=settings.ASSISTANT_MAX_EXECUTION_SECONDS):
            return Response({"detail": "当前账号已有助手请求正在执行。"}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        try:
            response_message, created = prepare_chat(
                conversation,
                request_id=payload["request_id"],
                content=payload["content"],
            )
        except RuntimeError as exc:
            cache.delete(lock_key)
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        if not created:
            cache.delete(lock_key)
            return Response({"detail": "该请求已存在。"}, status=status.HTTP_409_CONFLICT)
        filters = {
            key: value.isoformat() if hasattr(value, "isoformat") else value
            for key, value in payload.items()
            if key not in {"request_id", "content"} and value is not None
        }

        def stream() -> Iterator[str]:
            try:
                yield _sse({"type": "start", "message_id": str(response_message.id)})
                orchestrator = AssistantOrchestrator(conversation, response_message)
                for event in orchestrator.stream(payload["content"], filters):
                    yield _sse(event)
            except (AIProviderError, serializers.ValidationError, ValueError) as exc:
                code = exc.code if isinstance(exc, AIProviderError) else "ASSISTANT_MODEL_CONFIGURATION_INVALID"
                message = exc.safe_message if isinstance(exc, AIProviderError) else str(exc)
                AssistantMessage.objects.filter(pk=response_message.pk).update(
                    status=MessageStatus.FAILED,
                    error_code=code,
                    error_message=message[:500],
                    updated_at=timezone.now(),
                )
                AssistantConversation.objects.filter(pk=conversation.pk).update(
                    status=ConversationStatus.FAILED,
                    active_request_id=None,
                    updated_at=timezone.now(),
                )
                yield _sse({"type": "error", "code": code, "message": message})
            except GeneratorExit:
                AssistantMessage.objects.filter(pk=response_message.pk, status=MessageStatus.RUNNING).update(
                    status=MessageStatus.CANCELLED,
                    error_code="ASSISTANT_DISCONNECTED",
                    error_message="客户端连接已断开。",
                    updated_at=timezone.now(),
                )
                AssistantConversation.objects.filter(pk=conversation.pk, status=ConversationStatus.RUNNING).update(
                    status=ConversationStatus.CANCELLED,
                    active_request_id=None,
                    updated_at=timezone.now(),
                )
                raise
            finally:
                cache.delete(lock_key)

        response = StreamingHttpResponse(stream(), content_type="text/event-stream; charset=utf-8")
        response["Cache-Control"] = "no-cache, no-transform"
        response["X-Accel-Buffering"] = "no"
        return response

    @action(detail=True, methods=("post",))
    def cancel(self, request: Request, pk: str | None = None) -> Response:  # noqa: ARG002
        conversation = self.get_object()
        if conversation.status != ConversationStatus.RUNNING or not conversation.active_request_id:
            return Response({"status": conversation.status, "detail": "当前没有正在生成的回答。"})
        request_id = conversation.active_request_id
        AssistantConversation.objects.filter(pk=conversation.pk).update(
            status=ConversationStatus.CANCELLED,
            active_request_id=None,
            updated_at=timezone.now(),
        )
        AssistantMessage.objects.filter(request_id=request_id, status=MessageStatus.RUNNING).update(
            status=MessageStatus.CANCELLED,
            error_code="ASSISTANT_CANCELLED",
            error_message="用户已停止生成。",
            updated_at=timezone.now(),
        )
        cache.delete(f"assistant:user:{request.user.pk}:active")
        return Response({"status": ConversationStatus.CANCELLED, "request_id": request_id})


def _stream_replay(message: AssistantMessage) -> StreamingHttpResponse:
    def stream() -> Iterator[str]:
        yield _sse({"type": "start", "message_id": str(message.id), "replayed": True})
        if message.content:
            yield _sse({"type": "delta", "content": message.content})
        yield _sse({"type": "done", "message_id": str(message.id), "replayed": True})

    response = StreamingHttpResponse(stream(), content_type="text/event-stream; charset=utf-8")
    response["Cache-Control"] = "no-cache, no-transform"
    response["X-Accel-Buffering"] = "no"
    return response
