from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
from ai.providers.ollama import ollama_root
from django.core.cache import cache

from apps.assistant.models import AssistantModelProfile
from apps.assistant.security import validate_ai_endpoint


def _fetch_loaded(endpoint: str, key: str) -> dict[str, dict[str, Any]] | None:
    cache_key = "ollama:ps:" + hashlib.sha256(f"{endpoint}\0{key}".encode()).hexdigest()
    cached = cache.get(cache_key)
    if isinstance(cached, dict):
        return cached
    try:
        root = ollama_root(validate_ai_endpoint(endpoint, provider="ollama"))
        response = httpx.get(
            f"{root}/api/ps",
            headers={"Authorization": f"Bearer {key}"} if key else {},
            timeout=2.0,
            follow_redirects=False,
            trust_env=False,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            return None
        models = {
            str(item.get("name") or item.get("model")): item
            for item in data["models"]
            if isinstance(item, dict) and (item.get("name") or item.get("model"))
        }
    except Exception:
        # An unavailable status probe must never block model dispatch or change health.
        return None
    cache.set(cache_key, models, timeout=10)
    return models


def loaded_statuses(profiles: list[AssistantModelProfile]) -> dict[int, dict[str, Any]]:
    endpoints: dict[tuple[str, str], list[AssistantModelProfile]] = {}
    for profile in profiles:
        if profile.provider == "ollama" and profile.available:
            try:
                key = profile.get_api_key()
            except Exception:
                continue
            endpoints.setdefault((profile.base_url, key), []).append(profile)
    if not endpoints:
        return {}
    results: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(endpoints))) as executor:
        futures = {endpoint: executor.submit(_fetch_loaded, *endpoint) for endpoint in endpoints}
        for endpoint, future in futures.items():
            models = future.result()
            for profile in endpoints[endpoint]:
                state: dict[str, Any] = {"ollama_loaded": None}
                if models is not None:
                    model = models.get(profile.model) or models.get(profile.model + ":latest")
                    state["ollama_loaded"] = model is not None
                    if model:
                        size, vram = model.get("size"), model.get("size_vram")
                        if isinstance(size, int) and size > 0 and isinstance(vram, int):
                            state["ollama_gpu_percent"] = max(0, min(100, round(vram / size * 100)))
                        expires_at = model.get("expires_at")
                        if isinstance(expires_at, str):
                            state["ollama_expires_at"] = expires_at[:80]
                results[profile.pk] = state
    return results
