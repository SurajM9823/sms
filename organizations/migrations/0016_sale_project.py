from django.db import migrations, models
import django.db.models.deletion
class Migration(migrations.Migration):
    dependencies=[('organizations','0015_project_activity_contacts')]
    operations=[migrations.AddField(model_name='sale',name='project',field=models.ForeignKey(blank=True,null=True,on_delete=django.db.models.deletion.PROTECT,related_name='sales',to='organizations.project'))]
