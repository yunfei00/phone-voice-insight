from __future__ import annotations

import socket
from unittest.mock import patch

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient

from apps.assistant.model_pool import candidates, save_pool
from apps.assistant.models import AIModelService, AssistantModelProfile
from apps.assistant.service_health import mark_service_failed, service_cooling

BASE = "/api/v1/assistant/models/services/"


@pytest.mark.django_db
def test_service_import_and_rename_preserve_model_ids(api_client: APIClient) -> None:
    with patch("apps.assistant.service_catalog.validate_ai_endpoint", side_effect=lambda url, **_: url):
        response = api_client.post(
            BASE,
            {
                "name": "GPU server",
                "name_prefix": "5090",
                "provider": "openai_compatible",
                "base_url": "https://example.com/v1",
                "api_key": "original-key",
                "timeout_seconds": 120,
            },
            format="json",
        )
        assert response.status_code == 201, response.data
        service_id = response.data["id"]
        assert "api_key" not in response.data
        assert "api_key_ciphertext" not in response.data
        imported = api_client.post(
            f"{BASE}{service_id}/import-models/",
            {"models": ["model-a", "model-b", "model-a"]},
            format="json",
        )
        assert imported.status_code == 201, imported.data
        assert len(imported.data["created"]) == 2
        first, second = imported.data["created"]
        assert first["name"] == "5090 - model-a"
        assert first["timeout_seconds"] == 120
        assert first["service_id"] == service_id
        again = api_client.post(f"{BASE}{service_id}/import-models/", {"models": ["model-a"]}, format="json")
        assert again.data["created"] == []
        assert again.data["skipped"] == ["model-a"]
        edit = api_client.patch(
            f"/api/v1/assistant/models/{second['id']}/",
            {"automatic_name": False, "name": "My custom name"},
            format="json",
        )
        assert edit.status_code == 200, edit.data
        save_pool({first["id"]: 10, second["id"]: 20})
        updated = api_client.patch(
            f"{BASE}{service_id}/",
            {"name_prefix": "V100", "api_key": "replacement-key", "base_url": "https://example.org/v1"},
            format="json",
        )
        assert updated.status_code == 200, updated.data
        a = AssistantModelProfile.objects.get(pk=first["id"])
        b = AssistantModelProfile.objects.get(pk=second["id"])
        assert a.name == "V100 - model-a"
        assert b.name == "My custom name"
        assert a.model == "model-a"
        assert a.get_api_key() == b.get_api_key() == "replacement-key"
        assert a.base_url == b.base_url == "https://example.org/v1"
        assert [row.pk for row in candidates()] == [a.pk, b.pk]
        assert (
            api_client.patch(f"/api/v1/assistant/models/{a.pk}/", {"api_key": "different"}, format="json").status_code
            == 400
        )
        assert api_client.delete(f"{BASE}{service_id}/").status_code == 409
        assert api_client.patch(f"{BASE}{service_id}/", {"is_active": False}, format="json").status_code == 200
        assert not candidates()
        assert api_client.patch(f"{BASE}{service_id}/", {"is_active": True}, format="json").status_code == 200
        assert [row.pk for row in candidates()] == [a.pk, b.pk]


@pytest.mark.django_db
def test_service_failure_skips_siblings_but_not_other_services() -> None:
    user = get_user_model().objects.create_user(username="service-test-admin")
    service = AIModelService.objects.create(user=user, name="A", provider="fake")
    other = AIModelService.objects.create(user=user, name="B", provider="fake")
    a = AssistantModelProfile.objects.create(user=user, name="A1", provider="fake", model="a", service=service)
    b = AssistantModelProfile.objects.create(user=user, name="A2", provider="fake", model="b", service=service)
    c = AssistantModelProfile.objects.create(user=user, name="B1", provider="fake", model="c", service=other)
    cache.delete(f"ai:service:cooldown:{service.pk}")
    cache.delete(f"ai:service:cooldown:{other.pk}")
    save_pool({a.pk: 10, b.pk: 20, c.pk: 30})
    try:
        mark_service_failed(service.pk, "STRUCTURED_VALIDATION_FAILED")
        assert not service_cooling(service.pk)
        mark_service_failed(service.pk, "AI_CONNECTION_FAILED")
        assert service_cooling(service.pk)
        assert [row.pk for row in candidates()] == [c.pk]
    finally:
        cache.delete(f"ai:service:cooldown:{service.pk}")


@pytest.mark.django_db
@override_settings(ASSISTANT_AI_PRIVATE_HOST_ALLOWLIST=[])
def test_ollama_service_save_reports_unapproved_lan_host(api_client: APIClient) -> None:
    with patch.object(
        socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.100", 11434))]
    ):
        response = api_client.post(
            BASE,
            {"name": "Local Ollama", "provider": "ollama", "base_url": "http://192.168.1.100:11434"},
            format="json",
        )
    assert response.status_code == 400
    assert "ASSISTANT_AI_PRIVATE_HOST_ALLOWLIST" in str(response.data["detail"]["base_url"])


@pytest.mark.django_db
@override_settings(ASSISTANT_AI_PRIVATE_HOST_ALLOWLIST=["192.168.1.100"])
def test_ollama_save_without_model_and_discover_without_inference(api_client: APIClient) -> None:
    with (
        patch.object(
            socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.100", 11434))]
        ),
        patch("httpx.post") as post,
        patch("httpx.get") as get,
    ):
        response = api_client.post(
            BASE,
            {"name": "Local Ollama", "provider": "ollama", "base_url": "http://192.168.1.100:11434"},
            format="json",
        )
        assert response.status_code == 201, response.data
        assert response.data["model_count"] == 0
        post.assert_not_called()
        get.assert_not_called()
        get.return_value = httpx.Response(
            200,
            json={"models": [{"name": "gemma4:31b"}]},
            request=httpx.Request("GET", "http://192.168.1.100:11434/api/tags"),
        )
        result = api_client.get(f"{BASE}{response.data['id']}/available-models/")
        assert result.status_code == 200
        assert result.data["models"] == ["gemma4:31b"]
        assert get.call_args.args[0] == "http://192.168.1.100:11434/api/tags"
        post.assert_not_called()
