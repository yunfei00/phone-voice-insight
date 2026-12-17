"""Native Ollama adapter; keep the structured engine's provider-neutral contract."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from ai.providers.base import AIProviderError
from ai.providers.openai_compatible import OpenAICompatibleProvider
from ai.schemas.review_analysis import ReviewAnalysisInput


def ollama_root(base_url: str) -> str:
    root = base_url.rstrip("/")
    return root[:-3] if root.endswith("/v1") else root


def native_payload(
    *,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    thinking_mode: str,
    keep_alive: str,
    num_ctx: int,
    stream: bool = False,
    structured: bool = False,
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    options: dict[str, Any] = {"temperature": temperature, "num_predict": max_tokens}
    if num_ctx > 0:
        options["num_ctx"] = num_ctx
    payload: dict[str, Any] = {"model": model, "messages": messages, "stream": stream, "options": options}
    if keep_alive and keep_alive != "default":
        payload["keep_alive"] = int(keep_alive) if keep_alive in ("-1", "0") else keep_alive
    if thinking_mode in ("enabled", "disabled"):
        payload["think"] = thinking_mode == "enabled"
    if structured:
        payload["format"] = "json"
    if tools:
        payload["tools"] = tools
    return payload


def safe_server_detail(response: httpx.Response) -> str:
    """Expose useful diagnostic categories, never echo arbitrary remote content or credentials."""
    try:
        body = response.json()
        message = str(body.get("error", "")) if isinstance(body, dict) else ""
    except (ValueError, httpx.ResponseNotRead):
        message = ""
    lower = message.lower()
    for needles, label in (
        (("out of memory", "not enough memory", "requires more system memory", "oom"), "insufficient memory"),
        (("cuda", "cublas", "gpu"), "GPU/CUDA error"),
        (("runner", "terminated", "process has stopped"), "model runner failed"),
        (("context", "num_ctx"), "context limit"),
        (("not found", "does not exist"), "model or endpoint not found"),
        (("does not support thinking", "does not support think"), "thinking unsupported"),
        (("does not support tools",), "tools unsupported"),
        (("loading", "load model"), "model load failed"),
        (("overloaded", "queue"), "server overloaded"),
    ):
        if any(needle in lower for needle in needles):
            return f"HTTP {response.status_code}: {label}"
    return (
        f"HTTP {response.status_code}: server error" if response.status_code >= 500 else f"HTTP {response.status_code}"
    )


def check_native_status(response: httpx.Response) -> None:
    if response.status_code < 300:
        return
    status = response.status_code
    code = (
        "AI_RATE_LIMITED"
        if status == 429
        else "AI_AUTHENTICATION_FAILED"
        if status in (401, 403)
        else "AI_PROVIDER_5XX"
        if status >= 500
        else "AI_PROVIDER_ERROR"
    )
    raise AIProviderError(
        code,
        safe_server_detail(response),
        retriable=status == 429 or status >= 500,
        http_status=status,
        request_id=response.headers.get("x-request-id", ""),
    )


def native_to_completion(data: dict[str, Any]) -> dict[str, Any]:
    message = data.get("message")
    if not isinstance(message, dict):
        raise AIProviderError("AI_RESPONSE_FORMAT_ERROR", "Ollama response has no message")
    converted = dict(message)
    converted["reasoning_content"] = message.get("thinking")
    calls = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            continue
        function = dict(call["function"])
        if isinstance(function.get("arguments"), dict):
            function["arguments"] = json.dumps(function["arguments"], ensure_ascii=False)
        calls.append({"function": function})
    converted["tool_calls"] = calls
    prompt_count = data.get("prompt_eval_count")
    output_count = data.get("eval_count")
    return {
        "choices": [{"message": converted, "finish_reason": data.get("done_reason")}],
        "usage": {
            "prompt_tokens": prompt_count,
            "completion_tokens": output_count,
            "total_tokens": prompt_count + output_count
            if isinstance(prompt_count, int) and isinstance(output_count, int)
            else None,
        },
    }


class OllamaProvider(OpenAICompatibleProvider):
    provider_name = "ollama"

    def __init__(self, *, keep_alive: str = "10m", num_ctx: int = 0, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.keep_alive = keep_alive
        self.num_ctx = num_ctx

    def _user_message(self, text: str, request: ReviewAnalysisInput) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "user", "content": text}
        if request.images:
            message["images"] = [image.data_base64 for image in request.images]
        return message

    def _chat_completion(
        self, *, messages: list[dict[str, Any]], max_tokens: int, temperature: float
    ) -> tuple[dict[str, Any], int, str]:
        started = time.perf_counter()
        try:
            response = httpx.post(
                f"{ollama_root(self.base_url)}/api/chat",
                headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                json=native_payload(
                    model=self.model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    thinking_mode=self.thinking_mode,
                    keep_alive=self.keep_alive,
                    num_ctx=self.num_ctx,
                    structured=True,
                ),
                timeout=httpx.Timeout(self.timeout_seconds, connect=min(10.0, self.timeout_seconds)),
                follow_redirects=False,
                trust_env=False,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise AIProviderError("AI_CONNECTION_FAILED", "Ollama connection failed", retriable=True) from exc
        except httpx.TimeoutException as exc:
            raise AIProviderError("AI_TIMEOUT", "Ollama request timed out", retriable=True) from exc
        except httpx.HTTPError as exc:
            raise AIProviderError("AI_PROVIDER_ERROR", "Ollama request failed", retriable=True) from exc
        check_native_status(response)
        try:
            data = response.json()
            if not isinstance(data, dict) or data.get("done") is not True:
                raise ValueError("Incomplete Ollama response")
        except ValueError as exc:
            raise AIProviderError("AI_RESPONSE_FORMAT_ERROR", "Ollama response is invalid") from exc
        return (
            native_to_completion(data),
            round((time.perf_counter() - started) * 1000),
            response.headers.get("x-request-id", ""),
        )
