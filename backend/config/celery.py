"""Celery 应用初始化。"""

import logging
import os
from typing import Any

from celery import Celery
from celery.schedules import crontab
from celery.signals import worker_ready

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

app = Celery("phone_voice_insight")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

# Reconcile orphaned collection tasks independently of individual worker lifetimes.
app.conf.beat_schedule = {
    **(app.conf.beat_schedule or {}),
    "reconcile-collection-tasks": {
        "task": "reconcile_collection_tasks",
        "schedule": 30.0,
    },
    "reconcile-automatic-voice-pipeline": {
        "task": "reconcile_automatic_voice_pipeline",
        "schedule": 300.0,
    },
    "recover-stale-governance-ai-batches": {
        "task": "recover_stale_governance_ai_batches",
        "schedule": 60.0,
    },
    "dispatch-pending-structured-reviews": {
        "task": "dispatch_pending_structured_reviews",
        "schedule": 1800.0,
    },
    "dispatch-structured-model-pool": {
        "task": "dispatch_structured_pool",
        "schedule": 15.0,
    },
    "recover-stale-structured-batches": {
        "task": "recover_stale_structured_batches",
        "schedule": 300.0,
    },
    "dashboard-beat-heartbeat": {
        "task": "record_dashboard_beat_heartbeat",
        "schedule": 60.0,
    },
    "generate-daily-insight-reports": {
        "task": "generate_insight_reports",
        "schedule": crontab(hour=1, minute=10),
        "args": ("DAILY",),
    },
    "generate-weekly-insight-reports": {
        "task": "generate_insight_reports",
        "schedule": crontab(hour=1, minute=20),
        "args": ("WEEKLY",),
    },
    "reconcile-rag-index": {
        "task": "reconcile_rag_index",
        "schedule": 600.0,
    },
}


@worker_ready.connect
def reconcile_on_worker_ready(**_kwargs: Any) -> None:
    """Check abandoned tasks on startup, without assuming other workers are dead."""
    from apps.collection.tasks import reconcile_collection_tasks

    try:
        reconcile_collection_tasks.apply_async(countdown=2)
    except Exception:
        logging.getLogger(__name__).exception("collection_startup_reconcile_dispatch_failed")
