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
            "--allow-deactivations",
            action="store_true",
            help="Approve the deactivations a dry run reports, for syncs over Gavel's "
            "limit (sync_max_deactivations). Records that drop out after the dry run "
            "still need approving",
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
                allow_deactivate = None
                if options["allow_deactivations"] and not options["dry_run"]:
                    allow_deactivate = self.preview_deactivations(event)
                result = gavel_sync.sync_event(
                    event,
                    dry_run=options["dry_run"],
                    send_invites=options["send_invites"],
                    allow_deactivate=allow_deactivate,
                )
        except gavel_sync.GavelSyncError as e:
            message = str(e)
            deactivations = e.body.get("deactivations")
            if e.body.get("code") == "deactivation_confirmation_required" and deactivations:
                names = [
                    f"  {kind}: {record['name']} ({record['external_id']})"
                    for kind, records in deactivations.items() for record in records
                ]
                message += "\n" + "\n".join(names)
                message += "\nCheck these, then rerun with --allow-deactivations."
            raise CommandError(message)

        self.stdout.write(self.style.SUCCESS(
            f"Gavel responded for {event.name}:\n{json.dumps(result, indent=2)}"
        ))

    def preview_deactivations(self, event) -> dict:
        """The external_ids a dry run says the sync would deactivate, by kind."""
        preview = gavel_sync.sync_event(event, dry_run=True)
        changes = preview.get("changes", {})
        allow = {
            kind: [c["external_id"] for c in changes.get(kind, []) if c["action"] == "deactivated"]
            for kind in ("projects", "judges")
        }
        for kind, ids in allow.items():
            for external_id in ids:
                self.stderr.write(f"Approving deactivation of {kind[:-1]} {external_id}")
        return allow
