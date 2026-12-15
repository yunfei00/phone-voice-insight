from unittest.mock import patch

import httpx
import pytest
from ai.providers import AIProviderError, AIProviderSettings, get_ai_provider
from ai.providers.ollama import native_payload, safe_server_detail
from ai.schemas.review_analysis import ReviewAnalysisInput

from apps.assistant.models import AIModelService, AssistantModelProfile
from apps.assistant.providers import AssistantProviderClient, AssistantProviderSettings


@pytest.mark.parametrize(("policy", "expected"), [("10m", "10m"), ("-1", -1), ("0", 0), ("default", None)])
def test_native_payload_retention(policy: str, expected: str | int | None) -> None:
    payload = native_payload(
        model="gemma4:31b",
        messages=[{"role": "user", "content": "hello"}],
        temperature=0.1,
        max_tokens=8192,
        thinking_mode="disabled",
        keep_alive=policy,
        num_ctx=8192,
        structured=True,
    )
    assert payload.get("keep_alive") == expected
    assert ("keep_alive" in payload) == (expected is not None)
    assert payload["think"] is False
    assert payload["options"] == {"temperature": 0.1, "num_predict": 8192, "num_ctx": 8192}
    assert payload["format"] == "json"


def test_native_provider_uses_chat_endpoint_and_token_counts() -> None:
    provider = get_ai_provider(
        AIProviderSettings(
            provider="ollama",
            base_url="http://ollama.local:11434/v1",
            api_key="",
            model="gemma4:31b",
            thinking_mode="disabled",
            ollama_keep_alive="-1",
            ollama_num_ctx=8192,
        )
    )
    request = ReviewAnalysisInput(
        review_id="1",
        product_model="phone",
        content="hello",
        source="test",
        record_type="REPLY",
        author_role="USER",
    )
    response = httpx.Response(
        200,
        json={
            "done": True,
            "done_reason": "stop",
            "message": {"content": "{}"},
            "prompt_eval_count": 10,
            "eval_count": 4,
        },
    )
    with patch("ai.providers.ollama.httpx.post", return_value=response) as post:
        result = provider.analyze_review(request, prompt="Return JSON")
    assert result.content == "{}"
    assert result.total_tokens == 14
    assert post.call_args.args[0] == "http://ollama.local:11434/api/chat"
    assert post.call_args.kwargs["json"]["keep_alive"] == -1
    assert post.call_args.kwargs["json"]["options"]["num_ctx"] == 8192
    with patch(
        "ai.providers.ollama.httpx.post", return_value=httpx.Response(500, json={"error": "CUDA out of memory"})
    ):
        with pytest.raises(AIProviderError) as error:
            provider.analyze_review(request, prompt="Return JSON")
    assert error.value.code == "AI_PROVIDER_5XX"
    assert "HTTP 500: insufficient memory" in error.value.safe_message


def test_service_settings_inheritance_and_error_redaction() -> None:
    service = AIModelService(ollama_keep_alive="-1", ollama_num_ctx=8192)
    profile = AssistantModelProfile(service=service)
    assert profile.effective_ollama_keep_alive == "-1"
    assert profile.effective_ollama_num_ctx == 8192
    profile.ollama_keep_alive = "default"
    profile.ollama_num_ctx = 0
    assert profile.effective_ollama_keep_alive == "default"
    assert profile.effective_ollama_num_ctx == 0
    response = httpx.Response(500, json={"error": "secret-key"})
    assert safe_server_detail(response) == "HTTP 500: server error"


def test_assistant_uses_native_endpoint() -> None:
    client = AssistantProviderClient(
        AssistantProviderSettings(
            provider="ollama",
            base_url="http://ollama.local:11434/v1",
            api_key="",
            model="gemma4:31b",
            thinking_mode="",
            timeout_seconds=60,
            temperature=0.1,
            max_output_tokens=1500,
            ollama_keep_alive="30m",
        )
    )
    response = httpx.Response(200, json={"message": {"content": "OK"}, "done": True})
    with patch("apps.assistant.providers.httpx.post", return_value=response) as post:
        assert client.check_connectivity()["status"] == "ok"
    assert post.call_args.args[0] == "http://ollama.local:11434/api/chat"
    assert post.call_args.kwargs["json"]["keep_alive"] == "30m"
