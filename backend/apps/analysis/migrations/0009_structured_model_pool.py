import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("analysis", "0008_alter_structuredmanualdisposition_timestamps"),
        ("assistant", "0003_ragindexrun_ragdocument"),
    ]

    operations = [
        migrations.AddField(
            model_name="analysisbatch", name="pool_initialized", field=models.BooleanField(default=False)
        ),
        migrations.AddField(
            model_name="analysisbatch", name="pool_dispatch_token", field=models.CharField(blank=True, max_length=36)
        ),
        migrations.AddField(
            model_name="analysisbatch", name="pool_dispatch_until", field=models.DateTimeField(blank=True, null=True)
        ),
        migrations.CreateModel(
            name="StructuredPoolMember",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("enabled", models.BooleanField(default=True)),
                ("concurrency", models.PositiveSmallIntegerField(default=1)),
                ("requests_per_minute", models.PositiveSmallIntegerField(default=10)),
                ("priority", models.PositiveSmallIntegerField(default=100)),
                ("cooldown_until", models.DateTimeField(blank=True, null=True)),
                ("next_request_at", models.DateTimeField(blank=True, null=True)),
                ("failure_streak", models.PositiveSmallIntegerField(default=0)),
                ("last_error", models.CharField(blank=True, max_length=80)),
                ("last_success_at", models.DateTimeField(blank=True, null=True)),
                (
                    "profile",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="structured_pool_member",
                        to="assistant.assistantmodelprofile",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="StructuredPoolItem",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(default="PENDING", max_length=12)),
                ("lease_token", models.CharField(blank=True, max_length=36)),
                ("lease_until", models.DateTimeField(blank=True, null=True)),
                ("force_reclassify", models.BooleanField(default=False)),
                ("max_retries", models.PositiveSmallIntegerField(default=1)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("quality_failures", models.PositiveSmallIntegerField(default=0)),
                ("error_code", models.CharField(blank=True, max_length=80)),
                ("attempted_members", models.JSONField(blank=True, default=list)),
                ("batch", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="pool_items", to="analysis.analysisbatch")),
                ("content", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="structured_pool_items", to="reviews.reviewrecord")),
                ("member", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to="analysis.structuredpoolmember")),
                ("run", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to="analysis.analysisrun")),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("batch", "content"), name="uniq_structured_pool_batch_content"),
                ],
                "indexes": [
                    models.Index(fields=["batch", "status"], name="struct_pool_batch_status"),
                    models.Index(fields=["member", "status"], name="struct_pool_member_status"),
                    models.Index(fields=["content", "status"], name="struct_pool_content_status"),
                ],
            },
        ),
    ]
