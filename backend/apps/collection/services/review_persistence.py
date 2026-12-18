"""NormalizedReview 到 ReviewRecord 的短事务持久化。"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import asdict, dataclass, replace

from collectors.base import NormalizedReview
from collectors.honor_club.product_identity import identify_product
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.products.models import Brand, Product, ProductVariant
from apps.reviews.models import PendingHonorReview, ReviewDiscovery, ReviewRecord, ReviewStatus
from apps.sources.models import SourceProductVariant, SourceTarget

_WHITESPACE_PATTERN = re.compile(r"\s+")


@dataclass(frozen=True)
class PersistenceResult:
    review: ReviewRecord | None
    inserted: bool
    updated: bool = False


def resolve_product_variant(source_target: SourceTarget, review: NormalizedReview) -> ProductVariant | None:
    if source_target.product is None:
        return None
    if review.variant_external_id:
        mapping = (
            SourceProductVariant.objects.select_related("product_variant")
            .filter(
                source=source_target.source,
                product=source_target.product,
                external_id=review.variant_external_id,
                is_active=True,
            )
            .first()
        )
        if mapping is not None:
            return mapping.product_variant

    attributes = {key.casefold(): value.strip().casefold() for key, value in review.variant_attributes.items()}
    required = {"memory", "storage", "color"}
    if not required.issubset(attributes) or not all(attributes[key] for key in required):
        return None
    matches = source_target.product.variants.filter(
        memory__iexact=attributes["memory"],
        storage__iexact=attributes["storage"],
        color__iexact=attributes["color"],
        is_active=True,
    )
    return matches.first() if matches.count() == 1 else None


def build_content_hash(source_code: str, review: NormalizedReview) -> str:
    normalized_content = _WHITESPACE_PATTERN.sub(" ", review.content).strip()
    if review.external_id:
        material = f"{source_code}{review.external_id}{normalized_content}"
    else:
        published_at = review.published_at.isoformat() if review.published_at else ""
        material = f"{source_code}{review.record_type}{published_at}{normalized_content}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _badge_key(value: str) -> str:
    key = "".join(unicodedata.normalize("NFKC", value).casefold().split())
    return "荣耀" + key.removeprefix("honor") if key.startswith("honor") else key


def _badge_matches(device_name: str, products: list[Product]) -> list[Product]:
    key = _badge_key(device_name)
    if not key:
        return []
    return [
        product
        for product in products
        if any(_badge_key(name) == key for name in (product.name, *(alias.alias for alias in product.aliases.all())))
    ]


def _honor_model_label(device_name: str) -> str:
    normalized = unicodedata.normalize("NFKC", device_name).strip()
    match = re.fullmatch(r"(?:荣耀|honor)\s*([\w+ .-]{1,100})", normalized, flags=re.IGNORECASE)
    if not match:
        return ""
    model = match.group(1).strip()
    if not model or _badge_key(model) in {"手机", "设备", "客户端", "浏览器", "未知", "其他", "pc", "app", "官方"}:
        return ""
    return f"荣耀 {model}"


def _resolve_badge_product(device_name: str, products: list[Product]) -> tuple[int | None, bool]:
    # The second result distinguishes a blocked/ambiguous badge from an absent model.
    matches = _badge_matches(device_name, products)
    if matches:
        return (matches[0].pk, False) if len(matches) == 1 and matches[0].is_active else (None, True)
    label = _honor_model_label(device_name)
    if not label:
        return None, False

    # Serialize automatic registration under the brand row. Recheck the dictionary
    # after locking so concurrent collectors cannot register equivalent labels twice.
    with transaction.atomic():
        brand, _ = Brand.objects.get_or_create(code="HONOR", defaults={"name": "荣耀"})
        brand = Brand.objects.select_for_update().get(pk=brand.pk)
        if not brand.is_active:
            return None, True
        matches = _badge_matches(device_name, list(Product.objects.prefetch_related("aliases")))
        if matches:
            return (matches[0].pk, False) if len(matches) == 1 and matches[0].is_active else (None, True)
        product, _ = Product.objects.get_or_create(
            normalized_name=_badge_key(label),
            defaults={"brand": brand, "name": label, "series": "", "is_active": True},
        )
        if product.brand_id != brand.pk or not product.is_active:
            return None, True
        return product.pk, False


def persist_review(source_target: SourceTarget, review: NormalizedReview) -> PersistenceResult:
    content_hash = build_content_hash(source_target.source.code, review)
    product_variant = resolve_product_variant(source_target, review)
    ip_location = str(review.raw_data.get("ip_location") or review.raw_data.get("public_region") or "")
    profile_region = str(review.raw_data.get("profile_region") or "")
    raw_data = dict(review.raw_data)
    product_id = source_target.product_id
    if source_target.source.code == "HONOR_CLUB":
        products = list(Product.objects.prefetch_related("aliases"))
        aliases = {
            product.pk: [product.name, *(alias.alias for alias in product.aliases.all())]
            for product in products
            if product.is_active
        }
        identity = identify_product(
            device=str(raw_data.get("device_source") or ""),
            text=f"{review.title}\n{review.content}",
            aliases=aliases,
            official=review.is_official,
            topic_product_id=source_target.product_id,
        )
        if product_id is None and identity.device_name:
            badge_id, badge_blocked = _resolve_badge_product(identity.device_name, products)
            if badge_id is not None:
                candidates = tuple(sorted(set(identity.candidate_ids) | {badge_id}))
                identity = replace(
                    identity,
                    device_product_id=badge_id,
                    feedback_product_id=badge_id,
                    candidate_ids=candidates,
                    status="CONTEXT_ONLY" if review.is_official else "MATCHED",
                    evidence="official_device" if review.is_official else "device_priority",
                )
            elif badge_blocked:
                identity = replace(identity, feedback_product_id=None, status="CONFLICT", evidence="ambiguous_badge")
        raw_data["product_identity"] = asdict(identity)
        raw_data["product_identity"]["candidate_ids"] = list(identity.candidate_ids)
        if product_id is None:
            product_id = identity.feedback_product_id
    source_region = ip_location or profile_region
    region_evidence = "public_ip_region" if ip_location else "public_profile_region" if profile_region else ""
    defaults = {
        "source_target": source_target,
        "product_id": product_id,
        "product_variant": product_variant,
        "parent_external_id": review.parent_external_id or "",
        "title": review.title,
        "content": review.content,
        "rating": review.rating,
        "published_at": review.published_at,
        "source_region": source_region,
        "region_evidence": region_evidence,
        "author_role": review.author_role,
        "is_official": review.is_official,
        "is_append_review": review.is_append_review,
        "software_version": review.software_version,
        "source_url": review.source_url or source_target.target_url,
        "content_hash": content_hash,
        "raw_data": raw_data,
        "status": ReviewStatus.NORMALIZED,
        "collected_at": timezone.now(),
    }

    try:
        with transaction.atomic():
            if review.external_id:
                identity_types = (
                    ("REPLY", "OFFICIAL_REPLY")
                    if source_target.source.code == "HONOR_CLUB" and review.record_type in {"REPLY", "OFFICIAL_REPLY"}
                    else (review.record_type,)
                )
                instance = (
                    ReviewRecord.objects.select_for_update()
                    .filter(
                        source=source_target.source,
                        external_id=review.external_id,
                        record_type__in=identity_types,
                    )
                    .order_by("id")
                    .first()
                )
                if instance is None and product_id is None:
                    pending_values = {
                        **asdict(review),
                        "published_at": review.published_at.isoformat() if review.published_at else None,
                        "raw_data": raw_data,
                    }
                    PendingHonorReview.objects.update_or_create(
                        source_id=source_target.source_id,
                        external_id=review.external_id,
                        defaults={
                            "source_target": source_target,
                            "identity_status": raw_data["product_identity"]["status"],
                            "payload": pending_values,
                        },
                    )
                    return PersistenceResult(review=None, inserted=False)
                if instance is None:
                    instance = ReviewRecord.objects.create(
                        source=source_target.source,
                        external_id=review.external_id,
                        record_type=review.record_type,
                        **defaults,
                    )
                    created = True
                    updated = False
                else:
                    created = False
                    same_owner = instance.source_target_id == source_target.id
                    merged_raw_data = {**instance.raw_data, **raw_data} if same_owner else instance.raw_data
                    if same_owner and review.published_at is not None:
                        # A later successful fetch supersedes the earlier missing-time diagnosis.
                        merged_raw_data.pop("published_at_parse_reason", None)
                    mutable = {
                        "source_url": instance.source_url or review.source_url or source_target.target_url,
                        "raw_data": merged_raw_data,
                        "collected_at": defaults["collected_at"],
                    }
                    if same_owner and review.record_type == "THREAD" and review.title:
                        mutable["title"] = review.title
                    if not instance.source_region and defaults["source_region"]:
                        mutable["source_region"] = defaults["source_region"]
                        mutable["region_evidence"] = defaults["region_evidence"]
                    if instance.published_at is None and review.published_at is not None:
                        mutable["published_at"] = review.published_at
                    if same_owner and not instance.content.strip() and review.content.strip():
                        mutable["content"] = review.content
                        mutable["content_hash"] = content_hash
                    updated = any(getattr(instance, name) != value for name, value in mutable.items())
                    if updated:
                        for name, value in mutable.items():
                            setattr(instance, name, value)
                        instance.save(update_fields=(*mutable.keys(), "updated_at"))
                    if not same_owner:
                        ReviewDiscovery.objects.update_or_create(
                            review=instance,
                            source_target=source_target,
                            defaults={"listing_evidence": _listing_evidence(raw_data)},
                        )
                PendingHonorReview.objects.filter(source=instance.source, external_id=review.external_id).delete()
            else:
                if product_id is None:
                    raise ValueError("共享入口反馈缺少稳定标识")
                existing = ReviewRecord.objects.filter(
                    source=source_target.source,
                    product=source_target.product,
                    record_type=review.record_type,
                    content_hash=content_hash,
                ).first()
                if existing is not None:
                    if existing.source_target_id != source_target.id:
                        ReviewDiscovery.objects.get_or_create(review=existing, source_target=source_target)
                    return PersistenceResult(review=existing, inserted=False)
                instance = ReviewRecord.objects.create(
                    source=source_target.source,
                    external_id=None,
                    record_type=review.record_type,
                    **defaults,
                )
                created = True
                updated = False
    except IntegrityError:
        instance = ReviewRecord.objects.get(
            source=source_target.source,
            external_id=review.external_id,
            record_type=review.record_type,
        )
        created = False
        updated = False
        if instance.source_target_id != source_target.id:
            ReviewDiscovery.objects.get_or_create(review=instance, source_target=source_target)
    return PersistenceResult(review=instance, inserted=created, updated=updated)


def _listing_evidence(raw_data: dict[str, object]) -> dict[str, object]:
    return {
        key: raw_data[key]
        for key in ("forum_id", "forum_category", "forum_category_id", "topic_tags", "topic_name")
        if key in raw_data
    }
