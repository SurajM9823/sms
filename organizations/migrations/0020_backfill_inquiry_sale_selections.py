from django.db import migrations


def backfill(apps, schema_editor):
    Inquiry = apps.get_model('organizations', 'Inquiry')
    Sale = apps.get_model('organizations', 'Sale')
    Category = apps.get_model('organizations', 'ProductCategory')
    alias = schema_editor.connection.alias if schema_editor else 'default'
    for row in Inquiry.objects.using(alias).select_related('customer').iterator():
        if row.assigned_employee_id: row.assigned_employees.add(row.assigned_employee_id)
        label = ' '.join(row.interested_in.split())
        if label:
            category, _ = Category.objects.using(alias).get_or_create(
                organization_id=row.customer.organization_id, name__iexact=label, defaults={'name': label})
            row.categories.add(category.pk)
    for row in Sale.objects.using(alias).exclude(employee_id=None).iterator():
        row.employees.add(row.employee_id)


class Migration(migrations.Migration):
    dependencies = [('organizations', '0019_inquiry_assigned_employees_sale_employees_and_more')]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
