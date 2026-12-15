from django.core.cache import cache

SERVICE_ERRORS = {
    "AI_CONNECTION_FAILED",
    "AI_AUTHENTICATION_FAILED",
    "ASSISTANT_CONNECTION_FAILED",
    "ASSISTANT_AUTH_FAILED",
}


def service_cooling(service_id: int | None) -> bool:
    return service_id is not None and bool(cache.get(f"ai:service:cooldown:{service_id}"))


def mark_service_failed(service_id: int | None, code: str) -> None:
    if service_id is not None and code in SERVICE_ERRORS:
        cache.set(f"ai:service:cooldown:{service_id}", True, timeout=60)


def clear_service_cooldown(service_id: int) -> None:
    cache.delete(f"ai:service:cooldown:{service_id}")
