from __future__ import annotations

from typing import Any

from collectors.base import NormalizedReview
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.dateparse import parse_datetime

from apps.collection.services.review_persistence import persist_review
from apps.reviews.models import PendingHonorReview


class Command(BaseCommand):
    help = "离线重新匹配已暂存的荣耀反馈。不访问网络。"

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--after-id", type=int, default=0)

    def handle(self, *args: Any, **options: Any) -> None:
        del args
        limit = options["limit"]
        after = options["after_id"]
        if not 1 <= limit <= 1000 or after < 0:
            raise CommandError("批量上限须为 1 至 1000 且游标不可为负数")
        rows = list(PendingHonorReview.objects.filter(id__gt=after).order_by("id").values_list("id", flat=True)[:limit])
        matched = 0
        for row_id in rows:
            with transaction.atomic():
                item = PendingHonorReview.objects.select_for_update().filter(pk=row_id).first()
                if item is None:
                    continue
                values = dict(item.payload)
                values["published_at"] = parse_datetime(values["published_at"]) if values["published_at"] else None
                matched += persist_review(item.source_target, NormalizedReview(**values)).review is not None
        self.stdout.write(f"处理={len(rows)}; 匹配={matched}; 下次游标={rows[-1] if rows else after}")
