"""跨来源统一反馈记录。"""

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform

from apps.common.models import TimeStampedModel
from apps.products.models import Product, ProductVariant
from apps.sources.models import DataSource, SourceTarget


class RecordType(models.TextChoices):
    REVIEW = "REVIEW", "评价"
    APPEND_REVIEW = "APPEND_REVIEW", "追评"
    THREAD = "THREAD", "帖子"
    REPLY = "REPLY", "回复"
    OFFICIAL_REPLY = "OFFICIAL_REPLY", "官方回复"


class AuthorRole(models.TextChoices):
    USER = "USER", "用户"
    OFFICIAL = "OFFICIAL", "官方"
    MODERATOR = "MODERATOR", "版主"
    EXPERT = "EXPERT", "达人"
    UNKNOWN = "UNKNOWN", "未知"


class ReviewStatus(models.TextChoices):
    RAW = "RAW", "原始"
    NORMALIZED = "NORMALIZED", "已标准化"
    INVALID = "INVALID", "无效"


class ExclusionReason(models.TextChoices):
    NONE = "NONE", "不排除"
    EMPTY_CONTENT = "EMPTY_CONTENT", "空内容"
    OFFICIAL_CONTENT = "OFFICIAL_CONTENT", "官方内容"
    PRODUCT_NOT_MATCHED = "PRODUCT_NOT_MATCHED", "产品不相关"
    PAGE_NOISE = "PAGE_NOISE", "页面噪声"
    PROMOTIONAL = "PROMOTIONAL", "宣传内容"
    LOW_INFORMATION = "LOW_INFORMATION", "低信息"
    DUPLICATE = "DUPLICATE", "重复"
    INVALID_ENCODING = "INVALID_ENCODING", "无效编码"
    PARSER_ARTIFACT = "PARSER_ARTIFACT", "解析残留"
    NO_PRODUCT_EXPERIENCE_SIGNAL = "NO_PRODUCT_EXPERIENCE_SIGNAL", "无产品体验信号"
    SOCIAL_INTERACTION = "SOCIAL_INTERACTION", "纯社交互动"
    RESOURCE_SHARE = "RESOURCE_SHARE", "资源分享"
    PHOTO_SHARE = "PHOTO_SHARE", "图片作品分享"
    METADATA_REPLY = "METADATA_REPLY", "纯元数据回复"
    OTHER = "OTHER", "其他"


class ContentPurpose(models.TextChoices):
    PRODUCT_EXPERIENCE = "PRODUCT_EXPERIENCE", "产品体验"
    QUESTION = "QUESTION", "问题咨询"
    RESOURCE_SHARE = "RESOURCE_SHARE", "资源分享"
    PHOTO_SHARE = "PHOTO_SHARE", "图片作品分享"
    TUTORIAL = "TUTORIAL", "教程"
    SOCIAL_INTERACTION = "SOCIAL_INTERACTION", "社交互动"
    PROMOTIONAL = "PROMOTIONAL", "宣传"
    METADATA_REPLY = "METADATA_REPLY", "元数据回复"
    OTHER = "OTHER", "其他"


class ReviewRecord(TimeStampedModel):
    source = models.ForeignKey(DataSource, on_delete=models.PROTECT, related_name="reviews", verbose_name="来源")
    source_target = models.ForeignKey(
        SourceTarget,
        on_delete=models.PROTECT,
        related_name="reviews",
        verbose_name="采集入口",
    )
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="reviews", verbose_name="产品")
    product_variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.PROTECT,
        related_name="reviews",
        null=True,
        blank=True,
        verbose_name="产品版本",
    )
    external_id = models.CharField("外部标识", max_length=255, null=True, blank=True)
    parent_external_id = models.CharField("父记录外部标识", max_length=255, blank=True)
    record_type = models.CharField("记录类型", max_length=30, choices=RecordType.choices)
    title = models.CharField("标题", max_length=500, blank=True)
    content = models.TextField("内容")
    rating = models.DecimalField(
        "评分",
        max_digits=3,
        decimal_places=1,
        null=True,
        blank=True,
        validators=(MinValueValidator(0), MaxValueValidator(5)),
    )
    published_at = models.DateTimeField("发布时间", null=True, blank=True)
    source_region = models.CharField("公开地域", max_length=120, blank=True, default="", db_index=True)
    region_evidence = models.CharField("地域依据", max_length=40, blank=True, default="")
    software_version = models.CharField("软件版本", max_length=100, blank=True)
    author_role = models.CharField(
        "作者角色",
        max_length=20,
        choices=AuthorRole.choices,
        default=AuthorRole.UNKNOWN,
    )
    is_official = models.BooleanField("官方内容", default=False)
    is_append_review = models.BooleanField("追评", default=False)
    source_url = models.URLField("来源网址", max_length=1000, blank=True)
    content_hash = models.CharField("内容指纹", max_length=64, db_index=True)
    raw_data = models.JSONField("原始数据", default=dict)
    status = models.CharField("处理状态", max_length=20, choices=ReviewStatus.choices, default=ReviewStatus.RAW)
    collected_at = models.DateTimeField("采集时间")

    class Meta:
        ordering = ("-published_at", "-created_at")
        constraints = [
            models.UniqueConstraint(
                fields=("source", "external_id", "record_type"),
                condition=Q(external_id__isnull=False) & ~Q(external_id=""),
                name="uniq_review_source_external_type",
            )
        ]
        indexes = [
            models.Index(fields=("source", "record_type", "published_at"), name="review_source_type_time"),
            models.Index(fields=("product", "published_at"), name="review_product_time"),
            models.Index(fields=("record_type", "parent_external_id"), name="review_type_parent"),
            models.Index(KeyTextTransform("thread_id", "raw_data"), name="review_raw_thread"),
        ]
        verbose_name = "反馈记录"
        verbose_name_plural = verbose_name

    def __str__(self) -> str:
        return f"{self.get_record_type_display()} #{self.external_id or self.pk}"


class ReviewDiscovery(TimeStampedModel):
    """Additional collection provenance; the original owner stays on ReviewRecord."""

    review = models.ForeignKey(ReviewRecord, on_delete=models.CASCADE, related_name="discoveries")
    source_target = models.ForeignKey(SourceTarget, on_delete=models.CASCADE, related_name="review_discoveries")
    listing_evidence = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("review", "source_target"), name="uniq_review_discovery_target")]


class PendingHonorReview(TimeStampedModel):
    source = models.ForeignKey(DataSource, on_delete=models.PROTECT)
    source_target = models.ForeignKey(SourceTarget, on_delete=models.PROTECT)
    external_id = models.CharField(max_length=255)
    identity_status = models.CharField(max_length=24)
    payload = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=("source", "external_id"), name="pending_honor_external_unique")]


class ReviewQuality(TimeStampedModel):
    review = models.OneToOneField(
        ReviewRecord,
        on_delete=models.CASCADE,
        related_name="quality",
        verbose_name="反馈记录",
    )
    normalized_text = models.TextField("标准化文本", blank=True)
    has_meaningful_text = models.BooleanField("包含有效文本", default=False)
    is_product_related = models.BooleanField("产品相关", default=False)
    has_product_experience_signal = models.BooleanField("包含产品体验信号", default=False, db_index=True)
    context_required = models.BooleanField("需要上下文继承", default=False)
    content_purpose = models.CharField(
        "内容用途",
        max_length=30,
        choices=ContentPurpose.choices,
        default=ContentPurpose.OTHER,
        db_index=True,
    )
    is_official_content = models.BooleanField("官方内容", default=False)
    is_low_information = models.BooleanField("低信息", default=False)
    is_navigation_or_page_noise = models.BooleanField("页面噪声", default=False)
    is_promotional = models.BooleanField("宣传内容", default=False)
    is_duplicate = models.BooleanField("重复", default=False)
    duplicate_of = models.ForeignKey(
        ReviewRecord,
        on_delete=models.SET_NULL,
        related_name="duplicate_quality_records",
        null=True,
        blank=True,
        verbose_name="重复于",
    )
    eligible_for_ai = models.BooleanField("AI 语料可用", default=False, db_index=True)
    exclusion_reason = models.CharField(
        "排除原因",
        max_length=30,
        choices=ExclusionReason.choices,
        default=ExclusionReason.NONE,
        db_index=True,
    )
    quality_score = models.FloatField(
        "语料质量分",
        default=0.0,
        validators=(MinValueValidator(0.0), MaxValueValidator(1.0)),
    )
    flags_json = models.JSONField("规则标记", default=dict, blank=True)
    processor_version = models.CharField("处理器版本", max_length=50, db_index=True)
    processed_at = models.DateTimeField("处理时间")
    manual_override = models.BooleanField("人工覆盖", default=False)
    manual_eligible = models.BooleanField("人工可用判断", null=True, blank=True)
    manual_reason = models.TextField("人工覆盖原因", blank=True)

    class Meta:
        ordering = ("-processed_at", "-id")
        indexes = [
            models.Index(fields=("exclusion_reason", "quality_score"), name="quality_reason_score"),
            models.Index(fields=("processor_version", "eligible_for_ai"), name="quality_version_eligible"),
        ]
        verbose_name = "反馈数据质量"
        verbose_name_plural = verbose_name

    def __str__(self) -> str:
        return f"反馈 #{self.review_id} / {self.exclusion_reason}"


class ReviewQualityRun(TimeStampedModel):
    review = models.ForeignKey(
        ReviewRecord,
        on_delete=models.CASCADE,
        related_name="quality_runs",
        verbose_name="反馈记录",
    )
    processor_version = models.CharField("处理器版本", max_length=50)
    normalized_text = models.TextField("标准化文本", blank=True)
    has_product_experience_signal = models.BooleanField("包含产品体验信号", default=False)
    context_required = models.BooleanField("需要上下文继承", default=False)
    content_purpose = models.CharField(
        "内容用途",
        max_length=30,
        choices=ContentPurpose.choices,
        default=ContentPurpose.OTHER,
    )
    eligible_for_ai = models.BooleanField("AI 语料可用", default=False)
    exclusion_reason = models.CharField(
        "排除原因",
        max_length=30,
        choices=ExclusionReason.choices,
        default=ExclusionReason.NONE,
    )
    quality_score = models.FloatField(
        "语料质量分",
        default=0.0,
        validators=(MinValueValidator(0.0), MaxValueValidator(1.0)),
    )
    flags_json = models.JSONField("规则标记", default=dict, blank=True)
    processed_at = models.DateTimeField("处理时间")

    class Meta:
        ordering = ("review_id", "-processed_at")
        constraints = [
            models.UniqueConstraint(
                fields=("review", "processor_version"),
                name="uniq_quality_run_review_version",
            )
        ]
        verbose_name = "反馈治理版本记录"
        verbose_name_plural = verbose_name

    def __str__(self) -> str:
        return f"反馈 #{self.review_id} / {self.processor_version}"


class AnalysisCorpusItem(TimeStampedModel):
    review = models.OneToOneField(
        ReviewRecord,
        on_delete=models.CASCADE,
        related_name="corpus_item",
        verbose_name="反馈记录",
    )
    quality = models.OneToOneField(
        ReviewQuality,
        on_delete=models.CASCADE,
        related_name="corpus_item",
        verbose_name="治理结果",
    )
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="corpus_items", verbose_name="产品")
    source = models.ForeignKey(DataSource, on_delete=models.PROTECT, related_name="corpus_items", verbose_name="来源")
    record_type = models.CharField("记录类型", max_length=30, choices=RecordType.choices)
    author_role = models.CharField("作者角色", max_length=20, choices=AuthorRole.choices)
    normalized_text = models.TextField("标准化文本", blank=True)
    context_text = models.TextField("分析上下文", blank=True)
    eligible = models.BooleanField("可用于 AI", default=False, db_index=True)
    exclusion_reason = models.CharField(
        "排除原因",
        max_length=30,
        choices=ExclusionReason.choices,
        default=ExclusionReason.NONE,
        db_index=True,
    )
    quality_score = models.FloatField(
        "语料质量分",
        default=0.0,
        validators=(MinValueValidator(0.0), MaxValueValidator(1.0)),
    )
    corpus_version = models.CharField("语料版本", max_length=80, db_index=True)

    class Meta:
        ordering = ("review_id",)
        indexes = [
            models.Index(fields=("product", "corpus_version", "eligible"), name="corpus_product_version"),
            models.Index(fields=("source", "record_type", "eligible"), name="corpus_source_type"),
        ]
        verbose_name = "AI 分析语料"
        verbose_name_plural = verbose_name

    def __str__(self) -> str:
        return f"语料 #{self.review_id} / {self.corpus_version}"


class GovernanceTask(TimeStampedModel):
    """Persistent audit record for an explicitly initiated governance batch."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "等待执行"
        RUNNING = "RUNNING", "正在执行"
        SUCCESS = "SUCCESS", "已完成"
        PARTIAL = "PARTIAL", "部分失败"
        FAILED = "FAILED", "失败"

    class TriggerType(models.TextChoices):
        MANUAL = "MANUAL", "管理员手动"
        AUTOMATIC = "AUTOMATIC", "采集后自动"

    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="governance_tasks")
    source = models.ForeignKey(DataSource, on_delete=models.PROTECT, null=True, blank=True)
    requested_by = models.ForeignKey("auth.User", on_delete=models.PROTECT)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    trigger_type = models.CharField(
        max_length=16,
        choices=TriggerType.choices,
        default=TriggerType.MANUAL,
        db_index=True,
    )
    celery_task_id = models.CharField(max_length=100, blank=True, db_index=True)
    review_ids = models.JSONField(default=list)
    reprocess = models.BooleanField(default=False)
    total = models.PositiveIntegerField(default=0)
    processed = models.PositiveIntegerField(default=0)
    eligible = models.PositiveIntegerField(default=0)
    excluded = models.PositiveIntegerField(default=0)
    reused = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    failures = models.JSONField(default=list)
    error_message = models.TextField(blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-id")


class GovernanceAIReview(TimeStampedModel):
    """AI opinion is independent from rules and manual overrides."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "待复核"
        ACCEPTED = "ACCEPTED", "自动接受"
        REJECTED = "REJECTED", "自动排除"
        UNCERTAIN = "UNCERTAIN", "证据不足"
        ERROR = "ERROR", "技术失败"
        # Legacy values remain readable for existing rows and diagnostics.
        SUCCEEDED = "SUCCEEDED", "复核完成"
        REVIEW_REQUIRED = "REVIEW_REQUIRED", "需要人工确认"
        FAILED = "FAILED", "调用失败"

    quality = models.ForeignKey(ReviewQuality, on_delete=models.CASCADE, related_name="ai_reviews")
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PENDING, db_index=True)
    rule_eligible = models.BooleanField()
    ai_eligible = models.BooleanField(null=True, blank=True)
    confidence = models.FloatField(null=True, blank=True)
    reason = models.TextField(blank=True)
    evidence = models.TextField(blank=True)
    provider = models.CharField(max_length=64, blank=True)
    model_name = models.CharField(max_length=128, blank=True)
    prompt_version = models.CharField(max_length=40, default="governance_review_v1")
    input_hash = models.CharField(max_length=64, db_index=True)
    raw_response = models.JSONField(default=dict)
    error_code = models.CharField(max_length=80, blank=True)
    prompt_tokens = models.PositiveIntegerField(null=True, blank=True)
    completion_tokens = models.PositiveIntegerField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    human_decision = models.BooleanField(null=True, blank=True)
    human_reason = models.TextField(blank=True)
    human_reviewer = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.PROTECT)
    human_reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-id")
        indexes = [models.Index(fields=("quality", "input_hash"), name="gov_ai_quality_hash")]


class GovernanceAIBatch(TimeStampedModel):
    """Bounded manual AI-review batch with durable progress and ownership."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "等待执行"
        RUNNING = "RUNNING", "执行中"
        SUCCESS = "SUCCESS", "完成"
        PARTIAL = "PARTIAL", "部分失败"
        FAILED = "FAILED", "失败"
        STOPPED = "STOPPED", "已停止"

    root_batch = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="continuations"
    )
    scope_total = models.PositiveIntegerField(default=0)
    stop_requested = models.BooleanField(default=False)
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="governance_ai_batches")
    source = models.ForeignKey(
        "sources.DataSource",
        on_delete=models.PROTECT,
        related_name="governance_ai_batches",
        null=True,
        blank=True,
    )
    requested_by = models.ForeignKey("auth.User", on_delete=models.PROTECT)
    automatic = models.BooleanField(default=False, db_index=True)
    quality_ids = models.JSONField(default=list)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    celery_task_id = models.CharField(max_length=100, blank=True)
    total = models.PositiveIntegerField(default=0)
    processed = models.PositiveIntegerField(default=0)
    succeeded = models.PositiveIntegerField(default=0)
    review_required = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    accepted = models.PositiveIntegerField(default=0)
    rejected = models.PositiveIntegerField(default=0)
    uncertain = models.PositiveIntegerField(default=0)
    prompt_tokens = models.PositiveIntegerField(default=0)
    completion_tokens = models.PositiveIntegerField(default=0)
    failure_ids = models.JSONField(default=list)
    error_code = models.CharField(max_length=80, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-id")


class VoiceAutomationSetting(models.Model):
    """Singleton, database-persisted administrator control for automatic processing."""

    enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "自动处理设置"
        verbose_name_plural = "自动处理设置"
