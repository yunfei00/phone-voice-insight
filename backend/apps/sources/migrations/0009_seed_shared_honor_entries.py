from django.db import migrations


def seed_entries(apps, schema_editor):
    source_model = apps.get_model("sources", "DataSource")
    target_model = apps.get_model("sources", "SourceTarget")
    source = source_model.objects.using(schema_editor.connection.alias).filter(code="HONOR_CLUB").first()
    if source is None:
        return
    for kind, label, fid, sort in (
        ("PRODUCT_FORUM", "荣耀 Power 产品版块", 5268, "dateline"),
        ("FEEDBACK_FORUM", "荣耀问题反馈版块", 4508, "lastpost"),
    ):
        target_model.objects.using(schema_editor.connection.alias).get_or_create(
            source=source,
            name=label,
            defaults={
                "product": None,
                "target_type": kind,
                "target_url": f"https://club.honor.com/cn/forum-{fid}-1.html?filter={sort}",
                "is_active": False,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("sources", "0008_alter_sourcetarget_product_and_more")]
    operations = [migrations.RunPython(seed_entries)]
