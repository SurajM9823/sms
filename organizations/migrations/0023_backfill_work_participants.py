from django.db import migrations


def backfill(apps, schema_editor):
    WorkItem = apps.get_model('organizations', 'WorkItem')
    for work in WorkItem.objects.using(schema_editor.connection.alias).all().iterator():
        work.assigned_employees.add(work.assigned_employee_id)


class Migration(migrations.Migration):
    dependencies = [('organizations', '0022_workattachment_caption_workattachment_sha256_and_more')]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
