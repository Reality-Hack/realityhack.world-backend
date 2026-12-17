import json

from django.core.management.base import BaseCommand, CommandError

from infrastructure.models import Event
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
            help="Ask Gavel what a sync would change, without changing anything",
        )
        parser.add_argument(
            "--print-payload",
            action="store_true",
            help="Print the payload that would be sent, without contacting Gavel",
        )
        parser.add_argument(
            "--send-invites",
            action="store_true",
            help="Have Gavel email login links to newly added judges",
        )
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Clear the event's data from Gavel instead of syncing",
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

        if options["print_payload"]:
            payload = gavel_sync.build_payload(event)
            self.stdout.write(json.dumps(payload.to_json(), indent=2))
            for skipped in payload.skipped_projects:
                self.stderr.write(f"Skipped {skipped['name']}: {skipped['reason']}")
            return

        try:
            if options["clear"]:
                result = gavel_sync.clear_event(event)
            else:
                result = gavel_sync.sync_event(
                    event,
                    dry_run=options["dry_run"],
                    send_invites=options["send_invites"],
                )
        except gavel_sync.GavelSyncError as e:
            raise CommandError(str(e))

        self.stdout.write(self.style.SUCCESS(
            f"Gavel responded for {event.name}:\n{json.dumps(result, indent=2)}"
        ))
