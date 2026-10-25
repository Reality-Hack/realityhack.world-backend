import json

from django.core.management.base import BaseCommand, CommandError

from infrastructure.models import Event, GavelSyncLog
from infrastructure.services import gavel_sync


class Command(BaseCommand):
    help = "Push an event's projects and judges to Gavel (replaces export_gavel_data)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--event", help="Event ID to sync (defaults to the active event)"
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the payload instead of sending it",
        )
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Clear the event's synced data from Gavel instead of syncing",
        )

    def handle(self, *args, **options):
        if options["event"]:
            try:
                event = Event.objects.get(pk=options["event"])
            except (Event.DoesNotExist, ValueError):
                raise CommandError(f"No event with ID {options['event']}")
        else:
            event = Event.get_active()
            if event is None:
                raise CommandError("No active event; pass --event")

        if options["dry_run"]:
            payload = gavel_sync.build_payload(event)
            self.stdout.write(json.dumps(payload.to_json(), indent=2))
            for skipped in payload.skipped_projects:
                self.stderr.write(f"Skipped {skipped['name']}: {skipped['reason']}")
            return

        if options["clear"]:
            log = gavel_sync.clear_event(event)
        else:
            log = gavel_sync.sync_event(event)

        if log.status == GavelSyncLog.Status.FAILED:
            raise CommandError(log.error)
        self.stdout.write(self.style.SUCCESS(
            f"{log.get_action_display()} succeeded for {event.name}: "
            f"{log.project_count} projects, {log.judge_count} judges. "
            f"Gavel responded {log.response}"
        ))
