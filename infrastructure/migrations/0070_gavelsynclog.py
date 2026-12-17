import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('infrastructure', '0066_event_timezone_and_schedule'),
    ]

    operations = [
        migrations.CreateModel(
            name='GavelSyncLog',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('action', models.CharField(choices=[('sync', 'Sync'), ('clear', 'Clear')], max_length=5)),
                ('status', models.CharField(choices=[('success', 'Success'), ('error', 'Error')], max_length=7)),
                ('result', models.JSONField(blank=True, help_text='Body returned by Gavel, e.g. created/updated/deactivated counts', null=True)),
                ('error', models.TextField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('event', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='%(class)s_set', to='infrastructure.event')),
                ('triggered_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
    ]
