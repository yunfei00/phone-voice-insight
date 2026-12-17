from django.db import migrations, models


def mark_pending_image_items(apps, schema_editor):  # type: ignore[no-untyped-def]
    item_model = apps.get_model("analysis", "StructuredPoolItem")
    pending = item_model.objects.filter(status__in=("PENDING", "RUNNING", "FAILED")).select_related("content")
    changed = []
    for item in pending.iterator(chunk_size=500):
        data = item.content.raw_data
        if not isinstance(data, dict):
            continue
        entries = data.get("image_attachments")
        if data.get("attachment_parse_version") == "honor-attachments-v1" and isinstance(entries, list):
            item.prefer_vision = any(
                isinstance(entry, dict)
                and isinstance(entry.get("url"), str)
                and entry["url"].startswith("https://")
                for entry in entries
            )
            if item.prefer_vision:
                changed.append(item)
        if len(changed) >= 500:
            item_model.objects.bulk_update(changed, ["prefer_vision"])
            changed.clear()
    if changed:
        item_model.objects.bulk_update(changed, ["prefer_vision"])


class Migration(migrations.Migration):
    dependencies = [("analysis", "0012_evidence_source"), ("assistant", "0007_model_vision")]

    operations = [
        migrations.AddField(
            model_name="analysisrun", name="analysis_mode", field=models.CharField(default="TEXT", max_length=20)
        ),
        migrations.AddField(
            model_name="analysisrun", name="vision_image_count", field=models.PositiveSmallIntegerField(default=0)
        ),
        migrations.AddField(
            model_name="analysisrun", name="vision_reason", field=models.CharField(blank=True, max_length=50)
        ),
        migrations.AddField(
            model_name="structuredpoolitem", name="prefer_vision", field=models.BooleanField(default=False)
        ),
        migrations.RunPython(mark_pending_image_items, migrations.RunPython.noop),
    ]
