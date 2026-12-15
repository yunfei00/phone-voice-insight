"""Ordered assistant failover pool, independent of structured-analysis workers."""

from __future__ import annotations

from django.core.cache import cache
from django.db import transaction

from apps.assistant.models import AssistantModelProfile, AssistantModelSelection
from apps.assistant.service_health import service_cooling

PREFIX = "assistant-pool-"
COOLDOWN_SECONDS = 60


def configured_pool() -> list[tuple[int, AssistantModelProfile]]:
    rows = list(
        AssistantModelSelection.objects.filter(slot__startswith=PREFIX)
        .select_related("profile", "profile__service")
        .order_by("slot")
    )
    if rows:
        return [(int(row.slot[len(PREFIX) : len(PREFIX) + 4]), row.profile) for row in rows if row.profile]
    legacy = (
        AssistantModelSelection.objects.select_related("profile", "profile__service").filter(slot="assistant").first()
    )
    return [(100, legacy.profile)] if legacy and legacy.profile else []


def pool_status() -> list[dict[str, int | bool]]:
    return [
        {
            "model_id": profile.pk,
            "priority": priority,
            "is_active": profile.available,
            "cooling_down": bool(cache.get(f"assistant:model:cooldown:{profile.pk}"))
            or service_cooling(profile.service_id),
        }
        for priority, profile in configured_pool()
    ]


@transaction.atomic
def save_pool(configs: dict[int, int]) -> int:
    selection, _ = AssistantModelSelection.objects.get_or_create(slot="assistant")
    selection = AssistantModelSelection.objects.select_for_update().get(pk=selection.pk)
    ordered = sorted(configs.items(), key=lambda item: item[1])
    AssistantModelSelection.objects.filter(slot__startswith=PREFIX).delete()
    AssistantModelSelection.objects.bulk_create(
        [
            AssistantModelSelection(slot=f"{PREFIX}{priority:04d}-{index:02d}", profile_id=model_id)
            for index, (model_id, priority) in enumerate(ordered)
        ]
    )
    selection.profile_id = ordered[0][0]
    selection.save(update_fields=("profile", "updated_at"))
    return ordered[0][0]


def candidates() -> list[AssistantModelProfile]:
    active = [
        profile for _, profile in configured_pool() if profile.available and not service_cooling(profile.service_id)
    ]
    ready = [profile for profile in active if not cache.get(f"assistant:model:cooldown:{profile.pk}")]
    # If every model is cooling down, probe once in priority order instead of blocking recovery.
    return ready + [profile for profile in active if profile not in ready]


def mark_failed(profile_id: int) -> None:
    cache.set(f"assistant:model:cooldown:{profile_id}", True, timeout=COOLDOWN_SECONDS)


def mark_success(profile_id: int) -> None:
    cache.delete(f"assistant:model:cooldown:{profile_id}")
