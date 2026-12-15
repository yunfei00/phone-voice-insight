import django.db.models.deletion
from django.db import migrations, models
from django.db.models import Count, OuterRef, Subquery


def backfill_pool_profiles(apps, schema_editor):
    alias = schema_editor.connection.alias
    Run = apps.get_model("analysis", "AnalysisRun")
    Item = apps.get_model("analysis", "StructuredPoolItem")
    links = Item.objects.using(alias).filter(run_id=OuterRef("pk"), member_id__isnull=False).exclude(status="SKIPPED")
    unique_links = (
        links.order_by()
        .values("run_id")
        .annotate(profile_count=Count("member__profile_id", distinct=True))
        .filter(profile_count=1)
        .values("run_id")
    )
    Run.objects.using(alias).filter(
        pool_profile_id__isnull=True,
        started_at__isnull=False,
        pk__in=Subquery(unique_links),
    ).update(pool_profile_id=Subquery(links.order_by("pk").values("member__profile_id")[:1]))


class Migration(migrations.Migration):
    dependencies = [("analysis", "0009_structured_model_pool")]

    operations = [
        migrations.AddField(
            model_name="analysisrun",
            name="pool_profile",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="structured_pool_runs",
                to="assistant.assistantmodelprofile",
            ),
        ),
        migrations.RunPython(backfill_pool_profiles, migrations.RunPython.noop),
    ]
