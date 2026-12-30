"""Tests for pushing projects and judges to Gavel."""
from unittest.mock import ANY, MagicMock, patch

import requests
from django.core.management import CommandError, call_command
from django.test import override_settings
from rest_framework.test import APIClient

from infrastructure import event_context, factories, models
from infrastructure.keycloak import KeycloakRoles
from infrastructure.services import gavel_sync
from infrastructure.tests import EventTestCase

GAVEL_SETTINGS = {
    "GAVEL_URL": "https://gavel.example.com/",
    "GAVEL_SYNC_TOKEN": "secret-token",
}


def gavel_response(body=None, status_code=200):
    response = MagicMock(ok=status_code < 400, status_code=status_code, text=str(body))
    response.json.return_value = body
    return response


def gavel_summary(event):
    totals = {"total": 1, "active": 1, "locked": 0}
    return {
        "external_id": str(event.id),
        "name": event.name,
        "last_synced": "2026-12-05T12:00:00Z",
        "judging_started": False,
        "closed": True,
        "archived": False,
        "projects": totals,
        "judges": totals,
        "invites": {"unknown": 0, "pending": 1, "queued": 0, "sent": 0, "failed": 0},
        # Gavel only checks the worker for GET /api/events/<id>
        "email_worker": None,
    }


def sync_result(event, dry_run=False):
    counts = {
        "created": 1, "updated": 0, "unchanged": 0, "deactivated": 0,
        "deactivation_blocked": 0, "locked": 0,
    }
    return {
        "dry_run": dry_run,
        "event": gavel_summary(event),
        "projects": counts,
        "judges": counts,
    }


@override_settings(**GAVEL_SETTINGS)
@patch("infrastructure.services.gavel_sync.requests.request")
class GavelSyncTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.location = factories.LocationFactory(
            building=models.Location.Building.STATA,
            room=models.Location.Room.ROOM_124,
        )

        table = factories.TableFactory(number=7, location=self.location)
        self.team = factories.TeamFactory(name="Team Rocket", table=table)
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
        self.canceled_judge = canceled = factories.AttendeeFactory(
            first_name="Grace", last_name="Hopper", email="grace@example.com",
        )
        self.make_rsvp(
            canceled, models.ParticipationClass.JUDGE, models.EventRsvp.Status.CANCELED
        )
        self.make_rsvp(factories.AttendeeFactory(), models.ParticipationClass.PARTICIPANT)

        self.event_url = f"https://gavel.example.com/api/events/{self.active_event.id}"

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

    def sent_body(self, request):
        return request.call_args.kwargs["json"]

    def test_payload_contains_judgeable_projects_only(self, request):
        payload = gavel_sync.build_payload(self.active_event)

        self.assertEqual(payload.projects, [{
            "external_id": str(self.project.id),
            "name": "Rocket VR",
            "location": "Stata: 32-124, Table 7",
            "description": "By Team Rocket",
        }])
        skipped = {p["name"]: p["reason"] for p in payload.skipped_projects}
        self.assertEqual(skipped, {
            "Floating": "no table assigned",
            "Community": "community hack",
        })

    def test_project_location_format(self, request):
        cases = [
            (dict(location=self.location, floor="2"), "Stata: 32-124, Table 12 (floor 2)"),
            (dict(location=self.location, floor=" 3 "), "Stata: 32-124, Table 12 (floor 3)"),
            (dict(location=self.location, floor="2nd Floor"), "Stata: 32-124, Table 12 (2nd Floor)"),
            (dict(location=self.location, floor=""), "Stata: 32-124, Table 12"),
            (dict(location=None, floor="1"), "Table 12 (floor 1)"),
            (dict(location=None, floor=None), "Table 12"),
        ]
        for fields, expected in cases:
            with self.subTest(**fields):
                table = models.Table(number=12, **fields)
                self.assertEqual(gavel_sync.project_location(table), expected)

    def test_payload_contains_active_judges_only(self, request):
        payload = gavel_sync.build_payload(self.active_event)

        self.assertEqual(payload.judges, [{
            "external_id": str(self.judge.id),
            "name": "Ada Lovelace",
            "email": "ada@example.com",
            "description": "",
        }])

    def test_payload_is_scoped_to_event(self, request):
        other_event = factories.EventFactory()
        event_context.set_current_event(other_event)
        other_team = factories.TeamFactory(
            table=factories.TableFactory(location=factories.LocationFactory())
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
        self.assertEqual(payload.to_json()["name"], self.active_event.name)

    def test_sync_posts_to_event_scoped_endpoint_and_logs(self, request):
        request.return_value = gavel_response(sync_result(self.active_event))

        result = gavel_sync.sync_event(self.active_event, triggered_by=self.judge)

        method, url = request.call_args.args
        self.assertEqual((method, url), ("POST", f"{self.event_url}/sync"))
        self.assertEqual(
            request.call_args.kwargs["headers"], {"Authorization": "Bearer secret-token"}
        )
        body = self.sent_body(request)
        self.assertEqual(body["name"], self.active_event.name)
        self.assertEqual(len(body["projects"]), 1)
        self.assertEqual(len(body["judges"]), 1)
        self.assertEqual((body["dry_run"], body["send_invites"]), (False, False))

        log = models.GavelSyncLog.objects.for_event(self.active_event).get()
        self.assertEqual(log.action, models.GavelSyncLog.Action.SYNC)
        self.assertEqual(log.status, models.GavelSyncLog.Status.SUCCESS)
        self.assertEqual(log.triggered_by, self.judge)
        self.assertEqual(log.result, result)
        self.assertEqual(len(result["skipped_projects"]), 2)
        # skipped_projects is added by RH.world and never sent to Gavel
        self.assertNotIn("skipped_projects", body)

    def test_resync_sends_same_external_ids(self, request):
        request.return_value = gavel_response(sync_result(self.active_event))

        gavel_sync.sync_event(self.active_event)
        gavel_sync.sync_event(self.active_event)

        first, second = (call.kwargs["json"] for call in request.call_args_list)
        self.assertEqual(first, second)

    def test_dry_run_is_not_logged(self, request):
        request.return_value = gavel_response(sync_result(self.active_event, dry_run=True))

        result = gavel_sync.sync_event(self.active_event, dry_run=True, send_invites=True)

        self.assertTrue(result["dry_run"])
        self.assertTrue(self.sent_body(request)["dry_run"])
        # previews also say which projects would be left out, so admins can fix them first
        skipped = {p["name"]: p["reason"] for p in result["skipped_projects"]}
        self.assertEqual(skipped, {
            "Floating": "no table assigned",
            "Community": "community hack",
        })
        self.assertFalse(models.GavelSyncLog.objects.for_event(self.active_event).exists())

    def test_dry_run_never_requests_invites(self, request):
        request.return_value = gavel_response(sync_result(self.active_event, dry_run=True))

        gavel_sync.sync_event(self.active_event, dry_run=True, send_invites=True)

        body = self.sent_body(request)
        self.assertEqual((body["dry_run"], body["send_invites"]), (True, False))

    def test_dry_run_endpoint_never_requests_invites(self, request):
        request.return_value = gavel_response(sync_result(self.active_event, dry_run=True))

        response = self.client.post(
            f"/events/{self.active_event.id}/gavel-sync",
            {"dry_run": True, "send_invites": True},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.sent_body(request)["send_invites"])

    def test_sync_logs_connection_failure(self, request):
        request.side_effect = requests.ConnectionError("unreachable")

        with self.assertRaisesMessage(gavel_sync.GavelSyncError, "unreachable"):
            gavel_sync.sync_event(self.active_event)

        log = models.GavelSyncLog.objects.for_event(self.active_event).get()
        self.assertEqual(log.status, models.GavelSyncLog.Status.ERROR)
        self.assertIn("unreachable", log.error)

    def test_sync_reports_gavel_error_message(self, request):
        request.return_value = gavel_response(
            {"error": "judges[0] is missing name"}, status_code=400
        )

        with self.assertRaisesMessage(gavel_sync.GavelSyncError, "judges[0] is missing name"):
            gavel_sync.sync_event(self.active_event)

    @override_settings(GAVEL_URL="")
    def test_sync_requires_configuration(self, request):
        with self.assertRaises(gavel_sync.GavelSyncError) as raised:
            gavel_sync.sync_event(self.active_event)

        request.assert_not_called()
        self.assertEqual(raised.exception.status_code, 503)

    def test_clear_posts_to_clear_endpoint(self, request):
        request.return_value = gavel_response({
            "event": gavel_summary(self.active_event),
            "deleted": {"projects": 1, "judges": 1},
            "deactivated": {"projects": 0, "judges": 0},
        })

        gavel_sync.clear_event(self.active_event)

        self.assertEqual(request.call_args.args, ("POST", f"{self.event_url}/clear"))
        log = models.GavelSyncLog.objects.for_event(self.active_event).get()
        self.assertEqual(log.action, models.GavelSyncLog.Action.CLEAR)
        self.assertEqual(log.status, models.GavelSyncLog.Status.SUCCESS)

    def test_status_endpoint_for_unsynced_event(self, request):
        request.return_value = gavel_response({"error": "not found"}, status_code=404)

        response = self.client.get(f"/events/{self.active_event.id}/gavel-sync")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"gavel": None, "gavel_admin_url": None, "history": []})
        self.assertEqual(request.call_args.args, ("GET", self.event_url))

    def test_sync_status_and_history_endpoints(self, request):
        request.return_value = gavel_response(sync_result(self.active_event))
        response = self.client.post(
            f"/events/{self.active_event.id}/gavel-sync",
            {"send_invites": True}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        synced = response.json()
        self.assertEqual(len(synced.pop("skipped_projects")), 2)
        self.assertEqual(synced, sync_result(self.active_event))
        self.assertTrue(self.sent_body(request)["send_invites"])

        request.side_effect = requests.Timeout("slow")
        response = self.client.post(f"/events/{self.active_event.id}/gavel-clear")
        self.assertEqual(response.status_code, 502)
        self.assertIn("slow", response.json()["error"])

        request.side_effect = None
        request.return_value = gavel_response(gavel_summary(self.active_event))
        response = self.client.get(f"/events/{self.active_event.id}/gavel-sync")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["gavel"], gavel_summary(self.active_event))
        self.assertIsNone(data["gavel_admin_url"])
        self.assertEqual(
            [(entry["action"], entry["status"]) for entry in data["history"]],
            [("clear", "error"), ("sync", "success")],
        )
        clear_entry, sync_entry = data["history"]
        self.assertIsNone(clear_entry["result"])
        self.assertIn("slow", clear_entry["error"])
        self.assertEqual(sync_entry["result"], dict(synced, skipped_projects=ANY))
        self.assertIsNone(sync_entry["error"])

    def test_status_endpoint_reports_gavel_outage(self, request):
        request.side_effect = requests.ConnectionError("unreachable")

        response = self.client.get(f"/events/{self.active_event.id}/gavel-sync")

        self.assertEqual(response.status_code, 502)
        self.assertIn("unreachable", response.json()["error"])

    def test_gavel_request_errors_are_passed_through(self, request):
        details = [{"loc": ["judges", 0, "name"], "msg": "String should have at least 1 character"}]
        request.return_value = gavel_response({
            "error": "Invalid sync request: judges.0.name: String should have at least 1 character",
            "code": "validation_error",
            "details": details,
        }, status_code=400)

        response = self.client.post(f"/events/{self.active_event.id}/gavel-sync", {}, format="json")

        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(data["code"], "validation_error")
        self.assertEqual(data["details"], details)
        self.assertIn("judges.0.name", data["error"])

    def test_gavel_not_found_and_conflict_are_passed_through(self, request):
        request.return_value = gavel_response(
            {"error": "Event not found", "code": "not_found"}, status_code=404,
        )
        response = self.client.post(f"/events/{self.active_event.id}/gavel-clear")
        self.assertEqual((response.status_code, response.json()["code"]), (404, "not_found"))

        request.return_value = gavel_response(
            {"error": "Conflicting concurrent sync; please retry", "code": "concurrent_sync"},
            status_code=409,
        )
        response = self.client.post(f"/events/{self.active_event.id}/gavel-sync", {}, format="json")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "concurrent_sync"))

    def test_allow_deactivate_is_passed_to_gavel(self, request):
        request.return_value = gavel_response(sync_result(self.active_event))
        allow = {"projects": [str(self.project.id)], "judges": []}

        response = self.client.post(
            f"/events/{self.active_event.id}/gavel-sync", {"allow_deactivate": allow},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.sent_body(request)["allow_deactivate"], allow)

        # left out when not given, so Gavel applies its own default
        self.client.post(f"/events/{self.active_event.id}/gavel-sync", {}, format="json")
        self.assertNotIn("allow_deactivate", self.sent_body(request))

    def test_deactivation_confirmation_is_passed_through_and_logged(self, request):
        gavel_body = {
            "error": "Sync would deactivate 7 projects (limit 5)",
            "code": "deactivation_confirmation_required",
            "limit": 5,
            "deactivations": {
                "projects": [{"external_id": str(self.project.id), "name": "Rocket VR"}],
                "judges": [],
            },
        }
        request.return_value = gavel_response(gavel_body, status_code=409)

        response = self.client.post(
            f"/events/{self.active_event.id}/gavel-sync", {}, format="json",
        )

        self.assertEqual(response.status_code, 409)
        data = response.json()
        self.assertEqual(data["code"], "deactivation_confirmation_required")
        self.assertEqual(data["deactivations"], gavel_body["deactivations"])
        self.assertEqual(data["limit"], 5)
        log = models.GavelSyncLog.objects.for_event(self.active_event).get()
        self.assertEqual(log.status, models.GavelSyncLog.Status.ERROR)
        self.assertIn("Sync would deactivate 7 projects (limit 5)", log.error)

    @override_settings(GAVEL_PUBLIC_URL="https://judging.example.com/")
    def test_status_includes_gavel_admin_url(self, request):
        request.return_value = gavel_response(gavel_summary(self.active_event))
        response = self.client.get(f"/events/{self.active_event.id}/gavel-sync")
        self.assertEqual(response.json()["gavel_admin_url"], "https://judging.example.com/admin/")

    def invite_result(self, queued=()):
        return {
            "queued": [
                {"external_id": str(a.id), "name": a.first_name, "email": a.email} for a in queued
            ],
            "skipped": [],
            "invite_error": None,
            "event": gavel_summary(self.active_event),
        }

    def test_invites_are_passed_to_gavel(self, request):
        request.return_value = gavel_response(self.invite_result([self.judge]))

        response = self.client.post(
            f"/events/{self.active_event.id}/gavel-invites",
            {"external_ids": [str(self.judge.id)]}, format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), self.invite_result([self.judge]))
        self.assertEqual(
            request.call_args.args[1], f"{self.event_url}/invites",
        )
        self.assertEqual(self.sent_body(request), {"external_ids": [str(self.judge.id)]})

        self.client.post(
            f"/events/{self.active_event.id}/gavel-invites", {"only": "unsent"}, format="json",
        )
        self.assertEqual(self.sent_body(request), {"only": "unsent"})

    def test_invite_request_needs_exactly_one_selector(self, request):
        for body in [{}, {"only": "unsent", "external_ids": []}, {"only": "everyone"}]:
            with self.subTest(body=body):
                response = self.client.post(
                    f"/events/{self.active_event.id}/gavel-invites", body, format="json",
                )
                self.assertEqual(response.status_code, 400)
        request.assert_not_called()

    def test_email_disabled_is_passed_through(self, request):
        request.return_value = gavel_response(
            {"error": "Email is disabled in Gavel (disable_email)", "code": "email_disabled"},
            status_code=409,
        )
        response = self.client.post(
            f"/events/{self.active_event.id}/gavel-invites", {"only": "unsent"}, format="json",
        )
        self.assertEqual((response.status_code, response.json()["code"]), (409, "email_disabled"))

    def test_status_includes_the_email_worker(self, request):
        summary = dict(gavel_summary(self.active_event), email_worker={"up": False, "queued": 4})
        request.return_value = gavel_response(summary)
        response = self.client.get(f"/events/{self.active_event.id}/gavel-sync")
        self.assertEqual(response.json()["gavel"]["email_worker"], {"up": False, "queued": 4})

    def test_event_state_is_passed_to_gavel(self, request):
        opened = dict(gavel_summary(self.active_event), closed=False, judging_started=True)
        request.return_value = gavel_response(opened)

        response = self.client.post(
            f"/events/{self.active_event.id}/gavel-state", {"closed": False}, format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), opened)
        self.assertEqual(request.call_args.args[1], f"{self.event_url}/state")
        self.assertEqual(self.sent_body(request), {"closed": False})

    def test_invalid_event_state_is_refused(self, request):
        for body in [{}, {"archived": True, "closed": False}]:
            with self.subTest(body=body):
                response = self.client.post(
                    f"/events/{self.active_event.id}/gavel-state", body, format="json",
                )
                self.assertEqual(response.status_code, 400)
        request.assert_not_called()

    def test_archived_event_is_passed_through(self, request):
        request.return_value = gavel_response(
            {"error": "Event RH is archived; unarchive it to open judging",
             "code": "event_archived"},
            status_code=409,
        )
        response = self.client.post(
            f"/events/{self.active_event.id}/gavel-state", {"closed": False}, format="json",
        )
        self.assertEqual((response.status_code, response.json()["code"]), (409, "event_archived"))

    def test_other_gavel_errors_become_bad_gateway(self, request):
        # a rejected sync token is a server misconfiguration, not the caller's
        # auth failing, so it must not reach the frontend as a 401
        for status_code in (401, 403, 500):
            with self.subTest(status_code=status_code):
                request.return_value = gavel_response({"error": "nope"}, status_code=status_code)

                response = self.client.post(
                    f"/events/{self.active_event.id}/gavel-sync", {}, format="json",
                )

                self.assertEqual(response.status_code, 502)
                self.assertNotIn("code", response.json())
                self.assertIn(f"Gavel returned {status_code}", response.json()["error"])

    def test_unexpected_gavel_response_is_rejected_and_logged(self, request):
        result = sync_result(self.active_event)
        del result["event"]
        request.return_value = gavel_response(result)

        response = self.client.post(f"/events/{self.active_event.id}/gavel-sync", {}, format="json")

        self.assertEqual(response.status_code, 502)
        self.assertIn("unexpected response", response.json()["error"])
        log = models.GavelSyncLog.objects.for_event(self.active_event).get()
        self.assertEqual(log.status, models.GavelSyncLog.Status.ERROR)

    def test_status_rejects_unexpected_summary(self, request):
        request.return_value = gavel_response({"external_id": str(self.active_event.id)})

        response = self.client.get(f"/events/{self.active_event.id}/gavel-sync")

        self.assertEqual(response.status_code, 502)
        self.assertIn("unexpected response", response.json()["error"])

    def test_extra_gavel_fields_are_passed_through(self, request):
        # lets Gavel add fields before the backend serializers know about them
        request.return_value = gavel_response(dict(sync_result(self.active_event), future={"a": 1}))

        result = gavel_sync.sync_event(self.active_event)

        self.assertEqual(result["future"], {"a": 1})

    def change(self, external_id, action, name="", changes=None, missing=False, invite=None):
        return {
            "external_id": str(external_id), "name": name, "action": action,
            "changes": changes or {}, "missing": missing, "will_invite": False,
            "invite": invite,
        }

    def test_records_combine_gavel_changes_with_rh_data(self, request):
        deleted_project_id = "0f8fad5b-d9cb-469f-a165-70867728950e"
        location_change = {"location": {"from": "Table 3", "to": "Stata: 32-124, Table 7"}}
        request.return_value = gavel_response(dict(sync_result(self.active_event), changes={
            "projects": [
                self.change(self.project.id, "updated", "Rocket VR", location_change),
                # skipped this time, so Gavel deactivates it
                self.change(self.no_table_project.id, "deactivated", "Floating", missing=True),
                # deleted from RH.world, so only Gavel knows its name
                self.change(deleted_project_id, "deactivated", "Gone VR", missing=True),
                # imported into Gavel with an ID that isn't ours
                self.change("csv-7", "locked", "Imported", missing=True),
            ],
            "judges": [
                self.change(self.judge.id, "unchanged", "Ada Lovelace", invite={
                    "status": "sent", "sent_at": "2026-12-28T10:00:00Z", "error": None,
                }),
                self.change(self.canceled_judge.id, "deactivated", "G. Hopper", missing=True,
                            invite={"status": "failed", "sent_at": None, "error": "bounced"}),
            ],
        }))

        records = gavel_sync.sync_event(self.active_event)["records"]

        def project_record(**fields):
            return {
                "project_id": None, "name": None, "team_id": None, "team_name": None,
                "location": None, "changes": {}, "missing": False, "skipped_reason": None,
                **fields,
            }

        community_team = self.community_project.team
        self.assertEqual(records["projects"], [
            project_record(
                external_id=str(self.project.id), project_id=str(self.project.id),
                name="Rocket VR", team_id=str(self.team.id), team_name="Team Rocket",
                location="Stata: 32-124, Table 7", status="changed", changes=location_change,
            ),
            project_record(
                external_id=str(self.no_table_project.id),
                project_id=str(self.no_table_project.id), name="Floating",
                team_id=str(self.no_table_project.team.id), team_name="Tableless",
                status="removed", missing=True, skipped_reason="no table assigned",
            ),
            project_record(
                external_id=deleted_project_id, name="Gone VR", status="removed", missing=True,
            ),
            project_record(external_id="csv-7", name="Imported", status="locked", missing=True),
            project_record(
                external_id=str(self.community_project.id),
                project_id=str(self.community_project.id), name="Community",
                team_id=str(community_team.id), team_name="Open Lab",
                location=gavel_sync.project_location(community_team.table),
                status="skipped", skipped_reason="community hack",
            ),
        ])
        self.assertEqual(records["judges"], [
            {
                "external_id": str(self.judge.id), "attendee_id": str(self.judge.id),
                "name": "Ada Lovelace", "email": "ada@example.com", "sponsor_company": None,
                "status": "synced", "changes": {}, "missing": False,
                "invite_status": "sent", "invite_sent_at": "2026-12-28T10:00:00Z",
                "invite_error": None,
            },
            {
                "external_id": str(self.canceled_judge.id),
                "attendee_id": str(self.canceled_judge.id), "name": "Grace Hopper",
                "email": "grace@example.com", "sponsor_company": None,
                "status": "removed", "changes": {}, "missing": True,
                "invite_status": "failed", "invite_sent_at": None, "invite_error": "bounced",
            },
        ])
        # the stored log has the records too, for the history
        self.assertEqual(models.GavelSyncLog.objects.for_event(self.active_event).get().result["records"], records)

    def test_record_statuses(self, request):
        for action, status in [
            ("created", "new"), ("updated", "changed"), ("reactivated", "changed"),
            ("unchanged", "synced"), ("locked", "locked"), ("deactivated", "removed"),
            ("deactivation_blocked", "deactivation_blocked"),
        ]:
            with self.subTest(action=action):
                request.return_value = gavel_response(dict(
                    sync_result(self.active_event),
                    changes={"projects": [self.change(self.project.id, action)]},
                ))
                records = gavel_sync.sync_event(self.active_event, dry_run=True)["records"]
                self.assertEqual(records["projects"][0]["status"], status)
                self.assertEqual(records["judges"], [])

    def test_no_records_without_gavel_changes(self, request):
        # an older Gavel that doesn't report per-record changes
        request.return_value = gavel_response(sync_result(self.active_event))

        result = gavel_sync.sync_event(self.active_event)

        self.assertNotIn("records", result)
        self.assertEqual(len(result["skipped_projects"]), 2)

    def test_unexpected_gavel_changes_are_rejected(self, request):
        request.return_value = gavel_response(dict(
            sync_result(self.active_event),
            changes={"projects": [self.change(self.project.id, "exploded")]},
        ))

        with self.assertRaisesMessage(gavel_sync.GavelSyncError, "unexpected response"):
            gavel_sync.sync_event(self.active_event)

    def test_sync_endpoint_returns_records(self, request):
        request.return_value = gavel_response(dict(
            sync_result(self.active_event, dry_run=True),
            changes={"projects": [], "judges": [self.change(self.judge.id, "created")]},
        ))

        response = self.client.post(
            f"/events/{self.active_event.id}/gavel-sync", {"dry_run": True}, format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["records"]["judges"][0]["status"], "new")

    @override_settings(GAVEL_SYNC_TIMEOUT=30, GAVEL_STATUS_TIMEOUT=5)
    def test_status_uses_shorter_timeout(self, request):
        request.return_value = gavel_response(gavel_summary(self.active_event))
        gavel_sync.get_event_summary(self.active_event)
        self.assertEqual(request.call_args.kwargs["timeout"], 5)

        request.return_value = gavel_response(sync_result(self.active_event))
        gavel_sync.sync_event(self.active_event)
        self.assertEqual(request.call_args.kwargs["timeout"], 30)

    def test_endpoints_need_gavel_role(self, request):
        request.return_value = gavel_response(gavel_summary(self.active_event))
        roles = KeycloakRoles
        # admin alone doesn't include the gavel role
        refused = [
            [roles.ADMIN],
            [roles.ADMIN, roles.ORGANIZER, roles.VOLUNTEER],
            [roles.ATTENDEE, roles.JUDGE],
        ]
        endpoints = [
            ("get", f"/events/{self.active_event.id}/gavel-sync"),
            ("post", f"/events/{self.active_event.id}/gavel-sync"),
            ("post", f"/events/{self.active_event.id}/gavel-clear"),
            ("post", f"/events/{self.active_event.id}/gavel-invites"),
            ("post", f"/events/{self.active_event.id}/gavel-state"),
        ]
        for method, url in endpoints:
            for role_set in refused:
                with self.subTest(method=method, url=url, roles=role_set):
                    response = getattr(self.client, method)(
                        url, {}, format="json", HTTP_X_TEST_ROLES=",".join(role_set),
                    )
                    self.assertEqual(response.status_code, 403)
        request.assert_not_called()

        for role_set in ([roles.GAVEL], [roles.ADMIN, roles.GAVEL]):
            with self.subTest(roles=role_set):
                response = self.client.get(
                    endpoints[0][1], HTTP_X_TEST_ROLES=",".join(role_set),
                )
                self.assertEqual(response.status_code, 200)

    def test_management_command_approves_previewed_deactivations(self, request):
        preview = dict(sync_result(self.active_event, dry_run=True), changes={
            "projects": [self.change(self.project.id, "deactivated", "Rocket VR", missing=True)],
            "judges": [self.change(self.judge.id, "unchanged", "Ada Lovelace")],
        })
        request.side_effect = [gavel_response(preview), gavel_response(sync_result(self.active_event))]

        call_command(
            "sync_gavel", "--event", str(self.active_event.id), "--allow-deactivations",
            stdout=MagicMock(), stderr=MagicMock(),
        )

        dry_run_body, sync_body = [c.kwargs["json"] for c in request.call_args_list]
        self.assertTrue(dry_run_body["dry_run"])
        self.assertFalse(sync_body["dry_run"])
        self.assertEqual(
            sync_body["allow_deactivate"], {"projects": [str(self.project.id)], "judges": []},
        )

    def test_management_command_lists_deactivations_needing_approval(self, request):
        request.return_value = gavel_response({
            "error": "Sync would deactivate 7 projects (limit 5)",
            "code": "deactivation_confirmation_required",
            "deactivations": {"projects": [{"external_id": "p-1", "name": "Rocket VR"}]},
        }, status_code=409)

        with self.assertRaisesMessage(CommandError, "projects: Rocket VR (p-1)"):
            call_command("sync_gavel", "--event", str(self.active_event.id))

    def test_management_command(self, request):
        request.return_value = gavel_response({"error": "bad token"}, status_code=401)

        with self.assertRaisesMessage(CommandError, "bad token"):
            call_command("sync_gavel", "--event", str(self.active_event.id))
