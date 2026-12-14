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
        parser.add_argument("--all", action="store_true", help="遍历当前全部待定记录")
        parser.add_argument("--dry-run", action="store_true", help="预览匹配结果, 不写入数据库")

    def handle(self, *args: Any, **options: Any) -> None:
        del args
        limit = options["limit"]
        after = options["after_id"]
        if not 1 <= limit <= 1000 or after < 0:
            raise CommandError("批量上限须为 1 至 1000 且游标不可为负数")
        # Freeze the upper boundary so concurrent collection cannot extend this run forever.
        queryset = PendingHonorReview.objects.filter(source__code="HONOR_CLUB", id__gt=after)
        last_id = queryset.order_by("-id").values_list("id", flat=True).first() or after
        processed = matched = 0
        cursor = after
        while True:
            rows = list(
                queryset.filter(id__gt=cursor, id__lte=last_id).order_by("id").values_list("id", flat=True)[:limit]
            )
            if not rows:
                break
            for row_id in rows:
                with transaction.atomic():
                    item = PendingHonorReview.objects.select_for_update().filter(pk=row_id).first()
                    if item is None:
                        continue
                    values = dict(item.payload)
                    values["published_at"] = parse_datetime(values["published_at"]) if values["published_at"] else None
                    matched += persist_review(item.source_target, NormalizedReview(**values)).review is not None
                    processed += 1
                    if options["dry_run"]:
                        transaction.set_rollback(True)
            cursor = rows[-1]
            self.stdout.write(f"累计处理={processed}; 匹配={matched}; 下次游标={cursor}")
            if not options["all"]:
                break
        mode = "预览(未写入)" if options["dry_run"] else "执行"
        self.stdout.write(
            f"{mode}: 处理={processed}; 匹配={matched}; 仍未匹配={processed - matched}; 下次游标={cursor}"
        )
