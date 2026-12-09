"""Conservative dictionary matching; a mention is not proof of the affected model."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class ProductIdentity:
    device_name: str
    device_key: str
    device_product_id: int | None
    feedback_product_id: int | None
    candidate_ids: tuple[int, ...]
    status: str
    evidence: str


def _key(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def identify_product(
    *,
    device: str,
    text: str,
    aliases: Mapping[int, Sequence[str]],
    official: bool = False,
    topic_product_id: int | None = None,
) -> ProductIdentity:
    device_name = re.sub("^\\s*来自\\s*[:\uff1a]?\\s*", "", device).strip()[:150]
    device_key = _key(device_name)
    text_key = unicodedata.normalize("NFKC", text).casefold()
    device_ids: set[int] = set()
    mentions: set[int] = set()
    for product_id, names in aliases.items():
        for name in names:
            label = _key(name)
            if not label:
                continue
            if label == device_key:
                device_ids.add(product_id)
            # The right boundary prevents Power from matching Power2 or Power 2.
            pattern = r"(?<![a-z0-9])" + r"\s*".join(map(re.escape, label))
            if label[-1].isascii() and label[-1].isalnum():
                pattern += r"(?![a-z0-9]|\s+\d)"
            if re.search(pattern, text_key):
                mentions.add(product_id)
    device_id = next(iter(device_ids)) if len(device_ids) == 1 else None
    candidates = tuple(sorted(mentions | device_ids))
    if official:
        return ProductIdentity(device_name, device_key, device_id, None, candidates, "CONTEXT_ONLY", "official")
    if len(mentions) > 1 or len(device_ids) > 1 or (mentions and device_id and device_id not in mentions):
        return ProductIdentity(device_name, device_key, device_id, None, candidates, "CONFLICT", "multiple_signals")
    if mentions:
        return ProductIdentity(device_name, device_key, device_id, candidates[0], candidates, "MATCHED", "text")
    if device_id:
        return ProductIdentity(device_name, device_key, device_id, device_id, candidates, "MATCHED", "device")
    if device_key.startswith(("荣耀", "honor")):
        return ProductIdentity(device_name, device_key, None, None, (), "UNREGISTERED", "unmatched_honor_device")
    if topic_product_id is not None:
        return ProductIdentity(device_name, device_key, None, None, (topic_product_id,), "PENDING", "topic_hint")
    return ProductIdentity(device_name, device_key, None, None, (), "PENDING", "no_reliable_signal")
