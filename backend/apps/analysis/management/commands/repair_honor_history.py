"""Preview or explicitly repair a bounded set of historical Honor records."""

import json
from typing import Any

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError, CommandParser

from apps.accounts.models import UserRole
from apps.accounts.permissions import get_user_role
from apps.analysis.services.history_repair import HistoryRepairBusy, repair_honor_history
from apps.collection.services.orchestration import CollectionSourceBusy, StaleCollectionExecution


class Command(BaseCommand):
    help = "Preview historical Honor attachment/evidence defects; writes and external requests require --apply."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--product-id", type=int)
        parser.add_argument("--review-id", type=int, action="append", help="Exact review ID (repeatable)")
        parser.add_argument("--after-id", type=int, default=0)
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--scan-limit", type=int, default=5000)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--refetch", action="store_true", help="Re-fetch only known public detail pages")
        parser.add_argument("--max-pages", type=int, default=20)
        parser.add_argument("--enqueue", action="store_true", help="Admit exact eligible IDs to the model pool")
        parser.add_argument("--username", help="Existing administrator account for a new AI batch")
        parser.add_argument("--allow-text-fallback", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        del args
        if options["enqueue"] and not options["apply"]:
            raise CommandError("--enqueue requires --apply")
        if options["allow_text_fallback"] and not options["enqueue"]:
            raise CommandError("--allow-text-fallback requires --enqueue")
        if options["username"] and not options["enqueue"]:
            raise CommandError("--username requires --enqueue")
        user_id = None
        if options["enqueue"]:
            if not options["username"]:
                raise CommandError("--enqueue requires --username of an existing administrator")
            user = get_user_model().objects.filter(username=options["username"], is_active=True).first()
            if user is None or get_user_role(user) != UserRole.ADMIN:
                raise CommandError("administrator not found")
            user_id = user.pk
        if options["product_id"] is not None and options["product_id"] <= 0:
            raise CommandError("--product-id must be positive")
        if any(pk <= 0 for pk in options["review_id"] or []):
            raise CommandError("--review-id must be positive")
        try:
            result = repair_honor_history(
                product_id=options["product_id"],
                review_ids=options["review_id"],
                after_id=options["after_id"],
                limit=options["limit"],
                scan_limit=options["scan_limit"],
                apply=options["apply"],
                refetch=options["refetch"],
                max_pages=options["max_pages"],
                enqueue_user_id=user_id,
                allow_text_fallback=options["allow_text_fallback"],
            )
        except (ValueError, HistoryRepairBusy, CollectionSourceBusy, StaleCollectionExecution) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
