"""Tests for pushing projects and judges to Gavel."""
from unittest.mock import MagicMock, patch

import requests
from django.conf import settings
from django.test import override_settings
from rest_framework.test import APIClient

from infrastructure import event_context, factories, models
from infrastructure.services import gavel_sync
from infrastructure.tests import EventTestCase

GAVEL_SETTINGS = {
    "GAVEL_URL": "https://gavel.example.com/",
    "GAVEL_SYNC_TOKEN": "secret-token",
    # The test Keycloak middleware rejects @api_view routes outside the exempt
    # list; @keycloak_roles still checks the request's (admin) roles.
    "KEYCLOAK_EXEMPT_URIS": settings.KEYCLOAK_EXEMPT_URIS + [".*", "events/"],
}


def gavel_ok(body=None):
    response = MagicMock(ok=True, status_code=200)
    response.json.return_value = body or {"created": 1, "updated": 0}
    return response


@override_settings(**GAVEL_SETTINGS)
class GavelSyncTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.location = factories.LocationFactory(
            building=models.Location.Building.STATA,
            room=models.Location.Room.ROOM_124,
        )

        table = factories.TableFactory(number=7, location=self.location)
        self.team = factories.TeamFactory(
            name="Team Rocket", table=table, devpost_url="https://devpost.com/x",
            hardware_hack=True,
        )
        self.project = factories.ProjectFactory(name="Rocket VR", team=self.team)
        self.project.save()

        no_table_team = factories.TeamFactory(name="Tableless")
        self.no_table_project = factories.ProjectFactory(
            name="Floating", team=no_table_team
        )
        self.no_table_project.save()

        community_team = factories.TeamFactory(
            name="Open Lab", table=factories.TableFactory(location=self.location),
            community_hack=True,
        )
        self.community_project = factories.ProjectFactory(
            name="Community", team=community_team
        )
        self.community_project.save()

        self.judge = factories.AttendeeFactory(
            first_name="Ada", last_name="Lovelace", email="ada@example.com"
        )
        self.make_rsvp(self.judge, models.ParticipationClass.JUDGE)
        canceled = factories.AttendeeFactory()
        self.make_rsvp(
            canceled, models.ParticipationClass.JUDGE, models.EventRsvp.Status.CANCELED
        )
        self.make_rsvp(factories.AttendeeFactory(), models.ParticipationClass.PARTICIPANT)

    def make_rsvp(self, attendee, participation_class, status=None, event=None):
        return models.EventRsvp.objects.create(
            event=event or self.active_event,
            attendee=attendee,
            participation_class=participation_class,
            status=status or models.EventRsvp.Status.RSVP,
            us_visa_support_is_required=False,
            emergency_contact_name="Emergency Contact",
            personal_phone_number="+19048800020",
            emergency_contact_phone_number="+14072394137",
            emergency_contact_email=attendee.email,
            emergency_contact_relationship="Parent",
        )

    def test_payload_contains_judgeable_projects_only(self):
        payload = gavel_sync.build_payload(self.active_event)

        self.assertEqual(payload.projects, [{
            "external_id": str(self.project.id),
            "name": "Rocket VR",
            "location": "32-124, Table 7",
            "zone": "Stata",
            "description": "By Team Rocket",
            "link": "https://devpost.com/x",
            "tags": ["HardwareHack"],
        }])
        skipped = {p["name"]: p["reason"] for p in payload.skipped_projects}
        self.assertEqual(skipped, {
            "Floating": "no table assigned",
            "Community": "community hack",
        })

    def test_payload_contains_active_judges_only(self):
        payload = gavel_sync.build_payload(self.active_event)

        self.assertEqual(payload.judges, [{
            "external_id": str(self.judge.id),
            "name": "Ada Lovelace",
            "email": "ada@example.com",
            "description": "",
        }])

    def test_payload_is_scoped_to_event(self):
        other_event = factories.EventFactory()
        event_context.set_current_event(other_event)
        other_location = factories.LocationFactory()
        other_team = factories.TeamFactory(
            table=factories.TableFactory(location=other_location)
        )
        factories.ProjectFactory(team=other_team).save()
        self.make_rsvp(
            factories.AttendeeFactory(), models.ParticipationClass.JUDGE,
            event=other_event,
        )
        event_context.set_current_event(self.active_event)

        payload = gavel_sync.build_payload(self.active_event)

        self.assertEqual(len(payload.projects), 1)
        self.assertEqual(len(payload.judges), 1)
        self.assertEqual(payload.to_json()["event"]["external_id"], str(self.active_event.id))

    @patch("infrastructure.services.gavel_sync.requests.post")
    def test_sync_posts_payload_and_logs_success(self, post):
        post.return_value = gavel_ok({"created": 2})

        log = gavel_sync.sync_event(self.active_event)

        post.assert_called_once()
        url = post.call_args.args[0]
        self.assertEqual(url, f"https://gavel.example.com/api/sync/{self.active_event.id}")
        self.assertEqual(
            post.call_args.kwargs["headers"], {"Authorization": "Bearer secret-token"}
        )
        self.assertEqual(log.status, models.GavelSyncLog.Status.SUCCESS)
        self.assertEqual((log.project_count, log.judge_count), (1, 1))
        self.assertEqual(log.response, {"created": 2})

    @patch("infrastructure.services.gavel_sync.requests.post")
    def test_resync_sends_same_external_ids(self, post):
        post.return_value = gavel_ok()

        gavel_sync.sync_event(self.active_event)
        gavel_sync.sync_event(self.active_event)

        first, second = (call.kwargs["json"] for call in post.call_args_list)
        self.assertEqual(first, second)

    @patch("infrastructure.services.gavel_sync.requests.post")
    def test_sync_logs_failure(self, post):
        post.side_effect = requests.ConnectionError("unreachable")

        log = gavel_sync.sync_event(self.active_event)

        self.assertEqual(log.status, models.GavelSyncLog.Status.FAILED)
        self.assertIn("unreachable", log.error)

    @patch("infrastructure.services.gavel_sync.requests.post")
    def test_sync_logs_gavel_error_response(self, post):
        post.return_value = MagicMock(ok=False, status_code=403, text="bad token")

        log = gavel_sync.sync_event(self.active_event)

        self.assertEqual(log.status, models.GavelSyncLog.Status.FAILED)
        self.assertIn("403", log.error)

    @override_settings(GAVEL_URL="")
    @patch("infrastructure.services.gavel_sync.requests.post")
    def test_sync_requires_configuration(self, post):
        log = gavel_sync.sync_event(self.active_event)

        post.assert_not_called()
        self.assertEqual(log.status, models.GavelSyncLog.Status.FAILED)

    @patch("infrastructure.services.gavel_sync.requests.post")
    def test_clear_posts_to_clear_endpoint(self, post):
        post.return_value = gavel_ok({"deleted": 1})

        log = gavel_sync.clear_event(self.active_event)

        self.assertEqual(
            post.call_args.args[0],
            f"https://gavel.example.com/api/sync/{self.active_event.id}/clear",
        )
        self.assertEqual(log.action, models.GavelSyncLog.Action.CLEAR)
        self.assertEqual(log.status, models.GavelSyncLog.Status.SUCCESS)

    def test_preview_endpoint(self):
        response = self.client.get(f"/events/{self.active_event.id}/gavel-sync/preview")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["projects"]), 1)
        self.assertEqual(len(response.data["judges"]), 1)
        self.assertEqual(len(response.data["skipped_projects"]), 2)
        self.assertIsNone(response.data["last_sync"])

    @patch("infrastructure.services.gavel_sync.requests.post")
    def test_sync_and_history_endpoints(self, post):
        post.return_value = gavel_ok()

        response = self.client.post(f"/events/{self.active_event.id}/gavel-sync")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], models.GavelSyncLog.Status.SUCCESS)

        post.side_effect = requests.Timeout("slow")
        response = self.client.post(f"/events/{self.active_event.id}/gavel-sync/clear")
        self.assertEqual(response.status_code, 502)

        response = self.client.get(f"/events/{self.active_event.id}/gavel-sync/history")
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(
            [(log["action"], log["status"]) for log in response.data],
            [("S", "S"), ("C", "F")],
        )

        response = self.client.get(f"/events/{self.active_event.id}/gavel-sync/preview")
        self.assertEqual(response.data["last_sync"]["status"], "S")
