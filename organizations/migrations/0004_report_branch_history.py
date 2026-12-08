from django.db import migrations, models
import django.db.models.deletion


def fill_branches(apps, schema_editor):
    for name in ['DailyReport', 'FieldReport']:
        model = apps.get_model('organizations', name)
        for report in model.objects.using(schema_editor.connection.alias).select_related('employee__user').iterator():
            if not report.employee.user.branch_id:
                raise RuntimeError(f'Assign a branch to the employee account for {name} {report.pk} before migrating.')
            model.objects.using(schema_editor.connection.alias).filter(pk=report.pk).update(branch_id=report.employee.user.branch_id)


class Migration(migrations.Migration):
    dependencies = [('organizations', '0003_branch_manager_name_branch_status_and_more')]
    operations = [
        migrations.AddField(model_name='dailyreport', name='branch', field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name='daily_reports', to='organizations.branch')),
        migrations.AddField(model_name='fieldreport', name='branch', field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name='field_reports', to='organizations.branch')),
        migrations.RunPython(fill_branches, migrations.RunPython.noop),
        migrations.AlterField(model_name='dailyreport', name='branch', field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='daily_reports', to='organizations.branch')),
        migrations.AlterField(model_name='fieldreport', name='branch', field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='field_reports', to='organizations.branch')),
        migrations.RemoveConstraint(model_name='dailyreport', name='unique_employee_daily_report'),
        migrations.AddConstraint(model_name='dailyreport', constraint=models.UniqueConstraint(fields=('employee', 'branch', 'date'), name='unique_employee_daily_report')),
    ]
