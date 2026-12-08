from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tasks', '0014_task_args'),
    ]

    operations = [
        migrations.AddField(
            model_name='task',
            name='file_name',
            field=models.TextField(blank=True, null=True),
        ),
    ]
