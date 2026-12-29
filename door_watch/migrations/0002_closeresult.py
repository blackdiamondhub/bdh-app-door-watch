from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('door_watch', '0001_initial'),
    ]

    operations = [
        migrations.CreateModel(
            name='CloseResult',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('entity_id', models.CharField(max_length=255, unique=True)),
                ('state', models.CharField(max_length=16)),
                ('started', models.DateTimeField()),
                ('done_at', models.DateTimeField()),
            ],
        ),
    ]
