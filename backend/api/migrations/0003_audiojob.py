from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0002_snippet'),
    ]

    operations = [
        migrations.CreateModel(
            name='AudioJob',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('source', models.FileField(upload_to='audio/source/%Y/%m/')),
                ('name', models.CharField(max_length=255)),
                ('model', models.CharField(max_length=32)),
                ('result', models.JSONField(blank=True, default=dict)),
                ('outputs', models.JSONField(blank=True, default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
    ]
