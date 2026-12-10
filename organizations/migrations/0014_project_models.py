from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('organizations', '0013_customeractivity_request_fingerprint_and_more')]
    operations = [
        migrations.CreateModel(
            name='ProjectStage',
            fields=[('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')), ('name', models.CharField(max_length=100)), ('position', models.PositiveIntegerField(default=0)), ('active', models.BooleanField(default=True)), ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='project_stages', to='organizations.organization'))],
            options={'ordering': ['position', 'name']},
        ),
        migrations.CreateModel(
            name='ProjectType',
            fields=[('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')), ('name', models.CharField(max_length=100)), ('active', models.BooleanField(default=True)), ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='project_types', to='organizations.organization'))],
            options={'ordering': ['name']},
        ),
        migrations.CreateModel(
            name='Project',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')), ('name', models.CharField(max_length=200)), ('site_address', models.CharField(blank=True, max_length=500)), ('expected_quantity', models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True)), ('quantity_unit', models.CharField(blank=True, max_length=40)), ('interested_materials', models.JSONField(blank=True, default=list)), ('estimated_value', models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True)), ('currency', models.CharField(default='NPR', max_length=3)), ('expected_completion', models.DateField(blank=True, null=True)), ('status', models.CharField(choices=[('Planned', 'Planned'), ('Active', 'Active'), ('On Hold', 'On Hold'), ('Completed', 'Completed'), ('Cancelled', 'Cancelled')], default='Planned', max_length=12)), ('notes', models.TextField(blank=True, max_length=4000)), ('created_at', models.DateTimeField(auto_now_add=True)), ('updated_at', models.DateTimeField(auto_now=True)),
                ('assigned_employee', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='projects', to='organizations.employee')), ('branch', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='projects', to='organizations.branch')), ('created_by', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='created_projects', to='organizations.user')), ('customer', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='projects', to='organizations.customer')), ('inquiry', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='projects', to='organizations.inquiry')), ('organization', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='projects', to='organizations.organization')), ('project_type', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='projects', to='organizations.projecttype')), ('stage', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='projects', to='organizations.projectstage')),
            ],
            options={'ordering': ['-updated_at', '-pk']},
        ),
        migrations.AddConstraint(model_name='projecttype', constraint=models.UniqueConstraint(models.functions.Lower('name'), 'organization', name='unique_project_type_name_per_org')),
        migrations.AddConstraint(model_name='projectstage', constraint=models.UniqueConstraint(models.functions.Lower('name'), 'organization', name='unique_project_stage_name_per_org')),
    ]
