"""结构化分析和聚类的数据契约。"""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AspectName(StrEnum):
    BATTERY = "BATTERY"
    CHARGING = "CHARGING"
    HEATING = "HEATING"
    SIGNAL = "SIGNAL"
    PERFORMANCE = "PERFORMANCE"
    SYSTEM_FLUENCY = "SYSTEM_FLUENCY"
    SYSTEM_BUG = "SYSTEM_BUG"
    DISPLAY = "DISPLAY"
    CAMERA = "CAMERA"
    WEIGHT_AND_FEEL = "WEIGHT_AND_FEEL"
    BUILD_QUALITY = "BUILD_QUALITY"
    AUDIO_AND_CALL = "AUDIO_AND_CALL"
    DURABILITY = "DURABILITY"
    VALUE_FOR_MONEY = "VALUE_FOR_MONEY"
    AFTER_SALES = "AFTER_SALES"


class SentimentName(StrEnum):
    POSITIVE = "POSITIVE"
    NEUTRAL = "NEUTRAL"
    NEGATIVE = "NEGATIVE"
    MIXED = "MIXED"


class ContentType(StrEnum):
    USER_REVIEW = "USER_REVIEW"
    COMMUNITY_THREAD = "COMMUNITY_THREAD"
    COMMUNITY_REPLY = "COMMUNITY_REPLY"
    LOGISTICS_OR_SERVICE = "LOGISTICS_OR_SERVICE"
    OFFICIAL_REPLY = "OFFICIAL_REPLY"
    OTHER = "OTHER"


class VisionImage(StrictSchema):
    mime_type: Literal["image/jpeg", "image/png", "image/webp"]
    data_base64: str = Field(min_length=1, repr=False)


class ReviewAnalysisInput(StrictSchema):
    # Runtime-only image input, never serialized into the textual JSON prompt.
    images: list[VisionImage] = Field(default_factory=list, exclude=True, repr=False)
    review_id: str
    product_model: str
    content: str = Field(min_length=1)
    title: str | None = None
    source: str
    record_type: str
    content_purpose: str = "OTHER"
    author_role: str
    is_official: bool = False
    rating: float | None = Field(default=None, ge=0, le=5)
    software_version: str | None = None
    published_at: str | None = None
    device_source: str = ""
    thread_review_id: str = ""
    thread_title: str = ""
    thread_content: str = ""
    parent_review_id: str = ""
    parent_content: str = ""
    context_text: str = ""


class EvidenceReference(StrictSchema):
    review_id: str
    evidence_text: str = Field(min_length=1)


class AspectAnalysisItem(StrictSchema):
    aspect: AspectName
    sentiment: SentimentName
    sentiment_score: float | None = Field(default=None, ge=-1, le=1)
    issue_category: str = Field(default="", max_length=24)
    issue_summary: str = Field(default="", max_length=200)
    usage_scenario: str = Field(default="", max_length=100)
    evidence_text: str = Field(min_length=1)
    context_dependent: bool = False
    context_evidence_text: str = ""
    context_evidence_review_id: str = ""
    confidence: float = Field(ge=0, le=1)


class ReviewAnalysisOutput(StrictSchema):
    product_model: str
    is_valid_content: bool
    content_type: ContentType
    aspects: list[AspectAnalysisItem]
    software_version: str | None = None
    usage_scenarios: list[str]
    summary: str
    confidence: float = Field(ge=0, le=1)
    warnings: list[str]


class IssueClusterInput(StrictSchema):
    product_model: str
    aspect: AspectName
    items: list[EvidenceReference]


class IssueClusterOutput(StrictSchema):
    cluster_id: str
    title: str
    aspect: AspectName
    issue_category: str
    evidence: list[EvidenceReference]
    confidence: float = Field(ge=0, le=1)
