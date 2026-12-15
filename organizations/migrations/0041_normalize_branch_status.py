from django.db import migrations


def normalize_branch_status(apps, schema_editor):
    Branch = apps.get_model('organizations', 'Branch')
    Branch.objects.filter(status__iexact='active').exclude(status='Active').update(status='Active')
    Branch.objects.filter(status__iexact='inactive').exclude(status='Inactive').update(status='Inactive')


class Migration(migrations.Migration):

    dependencies = [
        ('organizations', '0040_leaverequest_is_payroll_finalized_and_more'),
    ]

    operations = [
        migrations.RunPython(normalize_branch_status, migrations.RunPython.noop),
    ]
