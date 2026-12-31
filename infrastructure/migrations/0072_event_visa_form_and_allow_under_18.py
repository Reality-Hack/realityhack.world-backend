from django.db import migrations, models

# Previously hardcoded in the frontend RSVP form.
VISA_SUPPORT_FORM_URL = 'https://forms.gle/gPY3qkBxQgzHCoi88'


def backfill_active_event(apps, schema_editor):
    Event = apps.get_model('infrastructure', 'Event')
    Event.objects.filter(
        is_active=True, visa_support_form_url__isnull=True
    ).update(visa_support_form_url=VISA_SUPPORT_FORM_URL)


class Migration(migrations.Migration):

    dependencies = [
        ('infrastructure', '0071_fix_soy_dairy_allergy_labels'),
    ]

    operations = [
        migrations.AddField(
            model_name='event',
            name='visa_support_form_url',
            field=models.URLField(blank=True, max_length=500, null=True),
        ),
        migrations.AddField(
            model_name='event',
            name='allow_under_18',
            field=models.BooleanField(
                default=True,
                help_text="When disabled, applications from people who will be 17 or "
                          "younger are rejected and hackers must confirm they'll be "
                          "18 or older to RSVP.",
            ),
        ),
        migrations.RunPython(backfill_active_event, migrations.RunPython.noop),
    ]
