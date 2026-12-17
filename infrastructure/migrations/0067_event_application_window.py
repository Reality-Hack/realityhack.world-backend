from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('infrastructure', '0066_event_timezone_and_schedule'),
    ]

    operations = [
        migrations.AddField(
            model_name='event',
            name='applications_open_at',
            field=models.DateTimeField(
                blank=True,
                null=True,
                help_text='When applications opened. Used for application stats; '
                          'falls back to the first application received when unset.',
            ),
        ),
        migrations.AddField(
            model_name='event',
            name='applications_close_at',
            field=models.DateTimeField(
                blank=True,
                null=True,
                help_text='When applications closed. Used for application stats; '
                          'falls back to the event start date when unset.',
            ),
        ),
    ]
