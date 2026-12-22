from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('common', '0005_role'),
    ]

    operations = [
        migrations.CreateModel(
            name='SearchDocumentDelete',
            fields=[
                ('id', models.BigAutoField(primary_key=True, serialize=False)),
                ('app_label', models.CharField(max_length=100)),
                ('model_name', models.CharField(max_length=100)),
                ('resource_id', models.BigIntegerField()),
                ('attempts', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'db_table': 'search_document_deletes',
            },
        ),
    ]
