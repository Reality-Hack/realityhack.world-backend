import copy
import importlib
import os
import random
import uuid
import re
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps as django_apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.http.response import JsonResponse
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient, APITestCase

from infrastructure import email, factories, keycloak, models, serializers, views
from infrastructure.utils import event_dates
from infrastructure.utils.rsvp_helpers import get_or_create_attendee_from_request
from infrastructure.management.commands import setup_test_data
from infrastructure.keycloak import KeycloakRoles
from infrastructure import event_context


class KeycloakTestMiddleware(object):
    def __init__(self, get_response):
        # Django response
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        request.roles = [
            KeycloakRoles.ATTENDEE, KeycloakRoles.MENTOR, KeycloakRoles.JUDGE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER,
            KeycloakRoles.GAVEL,
        ]
        # Opt-in overrides so tests can act as a specific, non-admin user:
        # X-Test-Roles is a comma-separated role list; Authorization is the
        # Keycloak "sub" (Attendee.authentication_id).
        test_roles = request.headers.get("X-Test-Roles")
        if test_roles is not None:
            request.roles = [role for role in test_roles.split(",") if role]
        if request.headers.get("Authorization"):
            request.userinfo = {"sub": request.headers.get("Authorization")}
        # There's condictions for these view_func.cls:
        # 1) @api_view -> view_func.cls is WrappedAPIView (validates in 'keycloak_roles' in decorators.py) -> True
        # 2) When it is a APIView, ViewSet or ModelViewSet with 'keycloak_roles' attribute -> False
        try:
            is_api_view = True if str(view_func.cls.__qualname__) == "WrappedAPIView" else False
        except AttributeError:
            is_api_view = False

        # Read if View has attribute 'keycloak_roles' (for APIView, ViewSet or ModelViewSet)
        # Whether View hasn't this attribute, it means all request method routes will be permitted.
        try:
            view_roles = view_func.cls.keycloak_roles if not is_api_view else []
        except AttributeError as e:
            return None
        if hasattr(view_func, "view_class") and view_func.view_class.__name__ == "me":
            request.userinfo = {"sub": request.headers.get("Authorization")}
            view_roles = ["GET", "PATCH"]
            return
        if request.method not in view_roles:
            # Match exemptions the way django_keycloak_auth does: regex on the full path.
            path = request.path_info.lstrip('/')
            if not any(re.match(m, path) for m in settings.KEYCLOAK_EXEMPT_URIS):
                return JsonResponse({'detail': PermissionDenied.default_detail}, status=PermissionDenied.status_code)


middleware = settings.MIDDLEWARE[:]
middleware.insert(
    middleware.index("django_keycloak_auth.middleware.KeycloakMiddleware") + 1,
    "infrastructure.tests.KeycloakTestMiddleware",
)
middleware.remove("django_keycloak_auth.middleware.KeycloakMiddleware")
keycloak_test = override_settings(
    MIDDLEWARE=middleware,
    KEYCLOAK_EXEMPT_URIS=settings.KEYCLOAK_EXEMPT_URIS + [".*"],
)


class EventTestCase(APITestCase):
    """
    Base test case that sets up an active event in thread-local storage.
    All test classes should inherit from this instead of APITestCase directly.
    """

    def setUp(self):
        """Set up an active event for all tests."""
        super().setUp()
        # Data migrations seed an active event; deactivate it so the
        # middleware's single-active-event fallback resolves to ours.
        models.Event.objects.update(is_active=False)
        self.active_event = factories.EventFactory(is_active=True)
        # Set it in thread-local storage
        event_context.set_current_event(self.active_event)
        # EventDetectionMiddleware clears the thread-local event after every
        # request; restore ours so factories and for_event() lookups made later
        # in the same test still resolve to the active event.
        patcher = patch(
            'infrastructure.middleware.clear_current_event',
            lambda: event_context.set_current_event(self.active_event),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        """Clear the event context after each test."""
        event_context.clear_current_event()
        super().tearDown()


EventTestCase = keycloak_test(EventTestCase)


@keycloak_test
class MeTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.location = factories.LocationFactory(room=models.Location.Room.ATLANTIS)
        self.table = factories.TableFactory(location=self.location)
        factories.GroupFactory()
        self.mock_attendee_model = factories.AttendeeFactory(
            application=factories.ApplicationFactory(resume=factories.UploadedFileFactory())
        )
        self.mock_attendee = serializers.AttendeeSerializer(self.mock_attendee_model).data
        mock_attendees = [
            factories.AttendeeFactory(
                application=factories.ApplicationFactory(resume=factories.UploadedFileFactory())
            ) for _ in range(setup_test_data.TEAM_SIZE - 1)]
        self.mock_attendees = [
            serializers.AttendeeSerializer(mock_attendee).data
            for mock_attendee in mock_attendees
        ]
        team = factories.TeamFactory(
            attendees=mock_attendees + [self.mock_attendee_model], table=self.table)
        self.mock_team = serializers.TeamSerializer(team).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()
    def test_get_me(self):
        response = self.client.get('/me/', headers={
            "Authorization": self.mock_attendee_model.authentication_id
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], self.mock_attendee["id"])

    def test_get_me_no_team(self):
        models.Team.objects.for_event(
            event_context.get_current_event()
        ).all().delete()
        response = self.client.get('/me/', headers={
            "Authorization": self.mock_attendee_model.authentication_id
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], self.mock_attendee["id"])

    def test_get_me_no_profile_image(self):
        models.Team.objects.for_event(
            event_context.get_current_event()
        ).all().delete()
        response = self.client.get('/me/', headers={
            "Authorization": self.mock_attendee_model.authentication_id
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], self.mock_attendee["id"])

    def test_partial_update_me(self):
        new_profile_image = factories.UploadedFileFactory()
        new_first_name = f"{self.mock_attendee['first_name']}partially_updated"
        new_last_name = f"{self.mock_attendee['last_name']}partially_updated"
        intended_tracks = [models.Track.COMMUNITY_HACKS.value, models.Track.AUGMENTED_INTELLIGENCE.value]
        prefers_destiny_hardware = [models.DestinyHardware.NEUROADAPTIVE.value]
        response = self.client.patch(
            f"/me/", {
                "first_name": new_first_name,
                "last_name": new_last_name,
                "profile_image": new_profile_image.id,
                "intended_tracks": intended_tracks,
                "prefers_destiny_hardware": prefers_destiny_hardware,
                "intended_hardware_hack": True,
            }, headers={
                "Authorization": self.mock_attendee_model.authentication_id
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_first_name, response.json()["first_name"])
        self.assertEqual(new_last_name, response.json()["last_name"])
        self.assertEqual(str(new_profile_image.id), response.json()["profile_image"])
        self.assertEqual(set(intended_tracks), set(response.json()["intended_tracks"]))
        self.assertEqual(set(prefers_destiny_hardware), set(response.json()["prefers_destiny_hardware"]))
        self.assertTrue(response.json()["intended_hardware_hack"])
        self.assertNotEqual(self.mock_attendee["first_name"], response.json()["first_name"])
        self.assertNotEqual(self.mock_attendee["last_name"], response.json()["last_name"])
        self.assertNotEqual(self.mock_attendee["profile_image"], response.json()["profile_image"])

    def test_partial_update_me_profile_photo_not_exists(self):
        response = self.client.patch(
            f"/me/", {
                "profile_image": str(uuid.uuid4()),
            }, headers={
                "Authorization": self.mock_attendee_model.authentication_id
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["profile_image"][0].code, "does_not_exist")


@keycloak_test
class AttendeeTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        factories.GroupFactory()
        mock_attendee = factories.AttendeeFactory(
            application=factories.ApplicationFactory(resume=factories.UploadedFileFactory())
        )
        self.mock_attendee_model = mock_attendee
        self.mock_attendee = serializers.AttendeeSerializer(mock_attendee).data
        self.mock_attendee_detail = serializers.AttendeeRSVPSerializer(mock_attendee).data
        self.mock_attendee_create = serializers.AttendeeRSVPCreateSerializer(mock_attendee).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_attendees(self):
        response = self.client.get('/attendees/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def get_attendee_alternate_choice(self, choice, choices):
        alternate_choice = choice
        while alternate_choice == choice:
            alternate_choice = random.choice(choices)
        return alternate_choice

    def get_attendees_with_filter(self, filter, search_term) -> str:
        return f"/attendees/?{filter}={search_term}"

    def test_get_attendees_filters(self):
        response = self.client.get(self.get_attendees_with_filter(
            "first_name", self.mock_attendee["first_name"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_attendees_with_filter(
            "first_name", f"fake{self.mock_attendee['first_name']}"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_attendees_with_filter(
            "last_name", self.mock_attendee["last_name"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_attendees_with_filter(
            "last_name", f"fake{self.mock_attendee['last_name']}"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_attendees_with_filter(
            "email", self.mock_attendee["email"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_attendees_with_filter(
            "email", f"fake{self.mock_attendee['email']}"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_attendees_with_filter(
            "communications_platform_username", self.mock_attendee["communications_platform_username"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_attendees_with_filter(
            "communications_platform_username", f"fake{self.mock_attendee['communications_platform_username']}"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_attendees_with_filter(
            "checked_in_at", str(datetime.now())))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

    def test_get_attendee(self):
        response = self.client.get(f"/attendees/{self.mock_attendee['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_attendee["id"], response.json()["id"])

    def test_get_attendee_404(self):
        response = self.client.get(f"/attendees/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_partial_update_attendee(self):
        self.assertIsNotNone(self.mock_attendee_model.authentication_id)
        original_authentication_id = self.mock_attendee_model.authentication_id
        mock_attendee = copy.deepcopy(self.mock_attendee_detail)
        new_last_name = f"{self.mock_attendee['last_name']}partially_updated"
        new_authentication_id = str(uuid.uuid4())
        response = self.client.patch(
            f"/attendees/{mock_attendee['id']}/", {"last_name": new_last_name, "authentication_id": new_authentication_id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_last_name, response.json()["last_name"])
        self.assertNotEqual(self.mock_attendee["last_name"], response.json()["last_name"])
        self.assertNotEqual(original_authentication_id, models.Attendee.objects.get(id=mock_attendee['id']).authentication_id)

@keycloak_test
class TeamTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.location = factories.LocationFactory(room=models.Location.Room.ATLANTIS)
        self.table = factories.TableFactory()
        group = factories.GroupFactory()
        mock_attendees = [
            factories.AttendeeFactory(
                application=factories.ApplicationFactory(resume=factories.UploadedFileFactory())
            ) for _ in range(
                setup_test_data.TEAM_SIZE + 1)]
        [mock_attendee.groups.set([group]) for mock_attendee in mock_attendees]
        self.mock_attendees = [
            serializers.AttendeeSerializer(mock_attendee).data
            for mock_attendee in mock_attendees
        ]
        team = factories.TeamFactory(
            attendees=mock_attendees[0:setup_test_data.TEAM_SIZE], table=self.table)
        self.mock_team = serializers.TeamSerializer(team).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_teams(self):
        response = self.client.get('/teams/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def get_teams_with_filter(self, filter, search_term) -> str:
        return f"/teams/?{filter}={search_term}"

    def test_get_teams_filters(self):
        response = self.client.get(self.get_teams_with_filter(
            "name", self.mock_team["name"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_teams_with_filter(
            "name", f"fake{self.mock_team['name']}"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_teams_with_filter(
            "attendees", self.mock_team["attendees"][0]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        fake_attendee = str(uuid.uuid4())
        response = self.client.get(self.get_teams_with_filter(
            "attendees", fake_attendee))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["attendees"][0].code, "invalid_choice")
        response = self.client.get(self.get_teams_with_filter(
            "table", self.mock_team["table"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_teams_with_filter(
            "table", str(uuid.uuid4())))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["table"][0].code, "invalid_choice")
        response = self.client.get(self.get_teams_with_filter(
            "table__number", self.table.number))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_teams_with_filter(
            "table__number", -1))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

    def test_get_team(self):
        response = self.client.get(f"/teams/{self.mock_team['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_team["id"], response.json()["id"])

    def test_get_team_404(self):
        response = self.client.get(f"/teams/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_get_team_no_project(self):
        team = models.Team.objects.for_event(
            event_context.get_current_event()
        ).get(pk=self.mock_team["id"])
        team.project = None
        team.save()
        response = self.client.get(f"/teams/{self.mock_team['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_team["id"], response.json()["id"])

    def test_create_team(self):
        table = factories.TableFactory()
        mock_team = serializers.TeamCreateSerializer(
            models.Team.objects.for_event(
                event_context.get_current_event()
            ).get(pk=self.mock_team["id"])).data
        mock_team["table"] = table.id
        mock_team["name"] = f"{self.mock_team['name']}updated"
        response = self.client.post('/teams/', mock_team)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(mock_team["name"], response.json()["name"])
        self.assertNotEqual(self.mock_team["id"], response.json()["id"])

    def test_partial_update_team(self):
        mock_team = serializers.TeamCreateSerializer(
            models.Team.objects.for_event(
                event_context.get_current_event()
            ).get(pk=self.mock_team["id"])).data
        new_name = f"{self.mock_team['name']}updated"
        mock_team = copy.deepcopy(self.mock_team)
        new_name = f"{self.mock_team['name']}partially_updated"
        mock_team["name"] = new_name
        response = self.client.patch(f"/teams/{mock_team['id']}/", {"name": new_name})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_name, response.json()["name"])
        self.assertNotEqual(self.mock_team["name"], response.json()["name"])

    def _set_event_flags(self, **flags):
        event = event_context.get_current_event()
        for name, value in flags.items():
            setattr(event, name, value)
        event.save(update_fields=list(flags))

    def test_table_requirement_flags_default_false(self):
        event = event_context.get_current_event()
        self.assertFalse(event.require_table_for_registration)
        self.assertFalse(event.require_table_for_census)
        data = self.client.get('/events/get-active/').json()
        self.assertFalse(data['require_table_for_registration'])
        self.assertFalse(data['require_table_for_census'])

    def test_create_team_without_table_when_not_required(self):
        response = self.client.post('/teams/', {"name": "No Table Team"})
        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.json()["table"])

    def test_create_team_without_table_when_required_for_registration(self):
        self._set_event_flags(require_table_for_registration=True)
        for body in ({"name": "No Table Team"}, {"name": "No Table Team", "table": ""}):
            response = self.client.post('/teams/', body)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), views.TeamViewSet.TABLE_REQUIRED_ERROR)

    def test_create_team_with_table_when_required_for_registration(self):
        self._set_event_flags(require_table_for_registration=True)
        table = factories.TableFactory()
        response = self.client.post('/teams/', {"name": "Table Team", "table": table.id})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(str(table.id), str(response.json()["table"]))

    def test_create_community_hack_team_without_table_when_required_for_registration(self):
        self._set_event_flags(require_table_for_registration=True)
        response = self.client.post(
            '/teams/', {"name": "Community Team", "community_hack": True}, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertTrue(models.Team.objects.all_events().get(id=response.json()["id"]).community_hack)

    def test_create_team_without_table_when_only_required_for_census(self):
        self._set_event_flags(require_table_for_census=True)
        response = self.client.post('/teams/', {"name": "No Table Team"})
        self.assertEqual(response.status_code, 201)

    def test_partial_update_never_blocked_by_table_flags(self):
        self._set_event_flags(require_table_for_registration=True, require_table_for_census=True)
        response = self.client.patch(
            f"/teams/{self.mock_team['id']}/", {"name": "Renamed"}, format='json')
        self.assertEqual(response.status_code, 200)
        response = self.client.patch(
            f"/teams/{self.mock_team['id']}/", {"table": None}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["table"])

    def test_partial_update_invalid_table_id_returns_400(self):
        response = self.client.patch(
            f"/teams/{self.mock_team['id']}/", {"table": {"id": ""}}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn("table", response.json())

    def test_partial_update_project_with_blank_urls(self):
        project = {"name": "Proj", "description": "Desc",
                   "repository_location": "", "submission_location": ""}
        response = self.client.patch(
            f"/teams/{self.mock_team['id']}/", {"project": project}, format='json')
        self.assertEqual(response.status_code, 200)
        saved = models.Project.objects.for_event(
            event_context.get_current_event()).get(team_id=self.mock_team['id'])
        self.assertEqual(saved.repository_location, "")
        self.assertEqual(saved.submission_location, "")

    def test_partial_update_project_rejects_non_url(self):
        project = {"name": "Proj", "description": "Desc",
                   "repository_location": "github.com/foo", "submission_location": ""}
        response = self.client.patch(
            f"/teams/{self.mock_team['id']}/", {"project": project}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn("repository_location", response.json())

    def _track_ids(self, model, count):
        """Create `count` choices of `model` for the current event and return their ids."""
        event = event_context.get_current_event()
        return [
            str(model.objects.create(event=event, code=f"T{i}", name=f"Test {i}").id)
            for i in range(count)
        ]

    def test_team_track_limits_default(self):
        data = self.client.get('/events/get-active/').json()
        self.assertEqual(data['max_team_tracks'], 1)
        self.assertEqual(data['max_team_technology_tracks'], 3)
        self.assertFalse(data['pencils_down'])

    def test_partial_update_tracks_within_limits(self):
        response = self.client.patch(f"/teams/{self.mock_team['id']}/", {
            "event_tracks": self._track_ids(models.EventTrack, 1),
            "event_destiny_hardware": self._track_ids(models.EventDestinyHardware, 3),
        }, format='json')
        self.assertEqual(response.status_code, 200)

    def test_partial_update_tracks_over_limits(self):
        response = self.client.patch(f"/teams/{self.mock_team['id']}/", {
            "event_tracks": self._track_ids(models.EventTrack, 2),
            "event_destiny_hardware": self._track_ids(models.EventDestinyHardware, 4),
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn("event_tracks", response.json())
        self.assertIn("event_destiny_hardware", response.json())

    def test_partial_update_tracks_respects_event_config(self):
        event = event_context.get_current_event()
        event.max_team_tracks = 2
        event.save(update_fields=['max_team_tracks'])
        response = self.client.patch(f"/teams/{self.mock_team['id']}/", {
            "event_tracks": self._track_ids(models.EventTrack, 2),
        }, format='json')
        self.assertEqual(response.status_code, 200)


@keycloak_test
class ProjectTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.location = factories.LocationFactory(room=models.Location.Room.ATLANTIS)
        self.table = factories.TableFactory()
        group = factories.GroupFactory()
        mock_attendees = [
            factories.AttendeeFactory(
                application=factories.ApplicationFactory(resume=factories.UploadedFileFactory())
            ) for _ in range(
                setup_test_data.TEAM_SIZE + 1)]
        [mock_attendee.groups.set([group]) for mock_attendee in mock_attendees]
        self.mock_attendees = [
            serializers.AttendeeSerializer(mock_attendee).data
            for mock_attendee in mock_attendees
        ]
        team = factories.TeamFactory(
            attendees=mock_attendees[0:setup_test_data.TEAM_SIZE], table=self.table)
        project = factories.ProjectFactory(team=team)
        self.mock_project = serializers.ProjectSerializer(project).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_projects(self):
        response = self.client.get('/projects/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def test_get_project(self):
        response = self.client.get(f"/projects/{self.mock_project['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_project["id"], response.json()["id"])

    def test_get_project_404(self):
        response = self.client.get(f"/projects/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_project(self):
        models.Project.objects.for_event(
            event_context.get_current_event()
        ).all().delete()
        mock_project = copy.deepcopy(self.mock_project)
        mock_project["name"] = f"{self.mock_project['name']}updated"
        response = self.client.post('/projects/', mock_project)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(mock_project["name"], response.json()["name"])
        self.assertNotEqual(self.mock_project["id"], response.json()["id"])

    def test_create_duplicate_team_project(self):
        mock_project = copy.deepcopy(self.mock_project)
        mock_project["name"] = f"{self.mock_project['name']}updated"
        response = self.client.post('/projects/', mock_project)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["team"][0].code, "unique")

    def test_partial_update_project(self):
        mock_attendee = copy.deepcopy(self.mock_project)
        new_name = f"{self.mock_project['name']}partially_updated"
        mock_attendee["name"] = new_name
        response = self.client.patch(
            f"/projects/{mock_attendee['id']}/", {"name": new_name})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_name, response.json()["name"])
        self.assertNotEqual(self.mock_project["name"], response.json()["name"])

@keycloak_test
class HardwareTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.hardware_type = factories.HardwareFactory()
        self.mock_hardware_type = serializers.HardwareSerializer(self.hardware_type).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_hardwares(self):
        response = self.client.get('/hardware/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def get_application_alternate_choice(self, choice, choices):
        alternate_choice = choice
        while alternate_choice == choice:
            alternate_choice = random.choice(choices)
        return alternate_choice

    def get_application_alternate_choices(self, choices_a, choices_b):
        alternate_choice = choices_a[0]
        while alternate_choice in choices_a:
            alternate_choice = random.choice(choices_b)
        return alternate_choice

    def get_hardwares_with_filter(self, filter, search_term) -> str:
        return f"/hardware/?{filter}={search_term}"

    def test_get_hardwares_filters(self):
        response = self.client.get(self.get_hardwares_with_filter(
            "relates_to_destiny_hardware", self.mock_hardware_type["relates_to_destiny_hardware"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_hardwares_with_filter(
            "tags", self.hardware_type.tags[0]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_hardwares_with_filter(
            "tags", ",".join(self.hardware_type.tags)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        choices = [x[0] for x in models.HardwareTags.choices]
        response = self.client.get(self.get_hardwares_with_filter(
            "tags", self.get_application_alternate_choices(
                self.hardware_type.tags, choices)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

    def test_get_hardware(self):
        response = self.client.get(f"/hardware/{self.mock_hardware_type['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_hardware_type["id"], response.json()["id"])

    def test_get_hardware_404(self):
        response = self.client.get(f"/hardware/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_hardware(self):
        models.Hardware.objects.for_event(
            event_context.get_current_event()
        ).all().delete()
        payload = {
            key: self.mock_hardware_type[key]
            for key in ("name", "description", "tags", "sponsor_company",
                        "relates_to_destiny_hardware")
        }
        payload["image"] = self.mock_hardware_type["image"]["id"]
        response = self.client.post('/hardware/', payload, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.mock_hardware_type["name"], response.json()["name"])
        self.assertNotEqual(self.mock_hardware_type["id"], response.json()["id"])

    def test_partial_update_hardware(self):
        mock_hardware_type = copy.deepcopy(self.mock_hardware_type)
        new_name = f"{self.mock_hardware_type['name']}partially_updated"
        mock_hardware_type["name"] = new_name
        response = self.client.patch(
            f"/hardware/{mock_hardware_type['id']}/", {"name": new_name})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_name, response.json()["name"])
        self.assertNotEqual(self.mock_hardware_type["name"], response.json()["name"])

@keycloak_test
class HardwareDeviceTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        mock_attendee = factories.AttendeeFactory(
            application=factories.ApplicationFactory(resume=factories.UploadedFileFactory())
        )
        self.mock_attendee = serializers.AttendeeSerializer(mock_attendee).data
        hardware_type = factories.HardwareFactory()
        self.mock_request = serializers.HardwareRequestSerializer(
            factories.HardwareRequestFactory(
                requester=mock_attendee,
                hardware=hardware_type
            )).data
        self.mock_hardware_type = serializers.HardwareSerializer(
            hardware_type).data
        hardware_device = factories.HardwareDeviceFactory(
            hardware=hardware_type, checked_out_to=None)
        self.mock_hardware_device = serializers.HardwareDeviceSerializer(
            hardware_device).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_hardware_devices(self):
        response = self.client.get('/hardwaredevices/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def test_get_hardware_device(self):
        response = self.client.get(
            f"/hardwaredevices/{self.mock_hardware_device['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_hardware_device["id"], response.json()["id"])

    def test_get_hardware_device_404(self):
        response = self.client.get(f"/hardwaredevices/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_hardware_device(self):
        models.HardwareDevice.objects.for_event(
            event_context.get_current_event()
        ).all().delete()
        mock_hardware_device = copy.deepcopy(self.mock_hardware_device)
        response = self.client.post('/hardwaredevices/', mock_hardware_device)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.mock_hardware_device["serial"], response.json()["serial"])
        self.assertNotEqual(self.mock_hardware_device["id"], response.json()["id"])

    def test_partial_update_hardware_device(self):
        mock_hardware_device = copy.deepcopy(self.mock_hardware_device)
        new_serial = f"{self.mock_hardware_type['name']}partially_updated"
        mock_hardware_device["serial"] = new_serial
        response = self.client.patch(
            f"/hardwaredevices/{mock_hardware_device['id']}/", {"serial": new_serial})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_serial, response.json()["serial"])
        self.assertNotEqual(
            self.mock_hardware_device["serial"], response.json()["serial"])

    def test_partial_update_hardware_device_check_out(self):
        mock_hardware_device = copy.deepcopy(self.mock_hardware_device)
        mock_hardware_device["checked_out_to"] = self.mock_request["id"]
        response = self.client.patch(
            f"/hardwaredevices/{mock_hardware_device['id']}/",
            {"checked_out_to": mock_hardware_device["checked_out_to"]}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            mock_hardware_device["checked_out_to"],
            str(response.json()["checked_out_to"])
        )

@keycloak_test
class HardwareRequestTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        factories.GroupFactory()
        self.mock_attendee = factories.AttendeeFactory(application=None)
        self.mock_attendees = [
            factories.AttendeeFactory(
                application=factories.ApplicationFactory(resume=factories.UploadedFileFactory())
            ) for _ in range(setup_test_data.TEAM_SIZE)
        ]
        self.mock_attendees.append(self.mock_attendee)
        self.location = factories.LocationFactory(room=models.Location.Room.ATLANTIS)
        self.mock_table = factories.TableFactory()
        self.mock_team = factories.TeamFactory(attendees=self.mock_attendees)
        self.mock_hardware = factories.HardwareFactory()
        self.mock_hardware_devices = [
            factories.HardwareDeviceFactory(
                hardware=self.mock_hardware, checked_out_to=None
            ) for _ in range(setup_test_data.NUMBER_OF_HARDWARE_DEVICES)
        ]
        self.mock_hardware_request = serializers.HardwareRequestCreateSerializer(factories.HardwareRequestFactory(
            hardware=self.mock_hardware, hardware_device=self.mock_hardware_devices[0],
            requester=self.mock_attendee, team=self.mock_team
        )).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_hardware_requests(self):
        response = self.client.get('/hardwarerequests/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def test_get_hardware_request(self):
        response = self.client.get(
            f"/hardwarerequests/{self.mock_hardware_request['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_hardware_request["id"], response.json()["id"])

    def test_get_hardware_request_404(self):
        response = self.client.get(f"/hardwarerequests/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_hardware_request(self):
        models.HardwareRequest.objects.for_event(event_context.get_current_event()).all().delete()
        mock_hardware_request = copy.deepcopy(self.mock_hardware_request)
        del mock_hardware_request["id"]
        response = self.client.post('/hardwarerequests/', mock_hardware_request)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.mock_hardware_request["reason"], response.json()["reason"])
        self.assertEqual(self.mock_hardware_request["requester"], response.json()["requester"])
        self.assertEqual(str(self.mock_hardware_request["team"]), response.json()["team"])
        self.assertEqual(self.mock_hardware_request["status"], response.json()["status"])
        self.assertNotEqual(self.mock_hardware_request["id"], response.json()["id"])

    def test_partial_update_hardware_request(self):
        mock_hardware_request = copy.deepcopy(self.mock_hardware_request)
        new_reason = f"{self.mock_hardware_request['reason']}partially_updated"
        mock_hardware_request["reason"] = new_reason
        response = self.client.patch(
            f"/hardwarerequests/{mock_hardware_request['id']}/", {"reason": new_reason})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_reason, response.json()["reason"])
        self.assertNotEqual(self.mock_hardware_request["reason"], response.json()["reason"])

@keycloak_test
class SkillTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        skill = factories.SkillFactory()
        self.mock_skill = serializers.SkillSerializer(skill).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_skills(self):
        response = self.client.get('/skills/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def test_get_skill(self):
        response = self.client.get(f"/skills/{self.mock_skill['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_skill["id"], response.json()["id"])

    def test_get_skill_404(self):
        response = self.client.get(f"/skills/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_skill(self):
        models.Skill.objects.for_event(
            event_context.get_current_event()
        ).all().delete()
        mock_skill = copy.deepcopy(self.mock_skill)
        response = self.client.post('/skills/', mock_skill)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.mock_skill["name"], response.json()["name"])
        self.assertNotEqual(self.mock_skill["id"], response.json()["id"])

    def test_partial_update_skill(self):
        mock_skill = copy.deepcopy(self.mock_skill)
        new_name = f"{self.mock_skill['name']}partially_updated"
        mock_skill["name"] = new_name
        response = self.client.patch(
            f"/skills/{mock_skill['id']}/", {"name": new_name})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_name, response.json()["name"])
        self.assertNotEqual(self.mock_skill["name"], response.json()["name"])

@keycloak_test
class SkillProficiencyTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        factories.GroupFactory()
        mock_attendee = factories.AttendeeFactory(
            application=factories.ApplicationFactory(resume=factories.UploadedFileFactory())
        )
        self.mock_attendee = serializers.AttendeeSerializer(mock_attendee).data
        skill = factories.SkillFactory()
        skill_proficiency = factories.SkillProficiencyFactory(
            attendee=mock_attendee, skill=skill)
        self.mock_skill_proficiency = serializers.SkillProficiencySerializer(
            skill_proficiency).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_skill_proficiencies(self):
        response = self.client.get('/skillproficiencies/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def test_get_skill_proficiency(self):
        response = self.client.get(
            f"/skillproficiencies/{self.mock_skill_proficiency['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_skill_proficiency["id"], response.json()["id"])

    def test_get_skill_proficiency_404(self):
        response = self.client.get(f"/skillproficiencies/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_skill_proficiency(self):
        mock_skill_proficiency = serializers.SkillProficiencyCreateSerializer(
            models.SkillProficiency.objects.for_event(
                event_context.get_current_event()
            ).get(pk=self.mock_skill_proficiency["id"])
        ).data
        models.SkillProficiency.objects.for_event(
            event_context.get_current_event()
        ).all().delete()
        response = self.client.post('/skillproficiencies/', mock_skill_proficiency)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            str(mock_skill_proficiency["skill"]), response.json()["skill"])
        self.assertNotEqual(
            self.mock_skill_proficiency["id"], response.json()["id"])

    def test_create_non_unique_skill_proficiency(self):
        mock_skill_proficiency = serializers.SkillProficiencyCreateSerializer(
            models.SkillProficiency.objects.for_event(
                event_context.get_current_event()
            ).get(pk=self.mock_skill_proficiency["id"])
        ).data
        response = self.client.post('/skillproficiencies/', mock_skill_proficiency)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["non_field_errors"][0].code, "unique")

    def test_partial_update_skill_proficiency(self):
        mock_skill = factories.SkillFactory()
        response = self.client.patch(
            f"/skillproficiencies/{self.mock_skill_proficiency['id']}/",
            {"skill": mock_skill.id}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(str(mock_skill.id), response.json()["skill"])
        self.assertNotEqual(
            self.mock_skill_proficiency["skill"], response.json()["skill"])

@keycloak_test
class TableTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.location = factories.LocationFactory(room=models.Location.Room.ATLANTIS)
        table = factories.TableFactory(location=self.location)
        self.mock_table = serializers.TableSerializer(table).data
        group = factories.GroupFactory()
        mock_attendees = [
            factories.AttendeeFactory(
                application=factories.ApplicationFactory(resume=factories.UploadedFileFactory())
            ) for _ in range(
                setup_test_data.TEAM_SIZE + 1)]
        [mock_attendee.groups.set([group]) for mock_attendee in mock_attendees]
        self.mock_attendees = [
            serializers.AttendeeSerializer(mock_attendee).data
            for mock_attendee in mock_attendees
        ]
        team = factories.TeamFactory(
            attendees=mock_attendees[0:setup_test_data.TEAM_SIZE], table=table)
        self.mock_team = serializers.TeamSerializer(team).data
        lighthouse = factories.LightHouseFactory()
        self.lighthouse = serializers.serialize_lighthouse(lighthouse).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_tables(self):
        response = self.client.get('/tables/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def test_get_table(self):
        response = self.client.get(f"/tables/{self.mock_table['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_table["id"], response.json()["id"])

    def test_get_table_404(self):
        response = self.client.get(f"/tables/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_table(self):
        mock_table = serializers.TableCreateSerializer(factories.TableFactory()).data
        mock_table["number"] += 1
        mock_table["location"] = self.location.id
        response = self.client.post('/tables/', mock_table)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(mock_table["number"], response.json()["number"])
        self.assertNotEqual(self.mock_table["id"], response.json()["id"])

    def test_partial_update_table(self):
        mock_table = serializers.TableCreateSerializer(
            models.Table.objects.for_event(
                event_context.get_current_event()
            ).get(pk=self.mock_table["id"])).data
        new_number = self.mock_table["number"] + 1
        mock_table["number"] = new_number
        response = self.client.patch(
            f"/tables/{mock_table['id']}/",{"number": new_number})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_number, response.json()["number"])
        self.assertNotEqual(self.mock_table["number"], response.json()["number"])


@keycloak_test
class ApplicationTests(EventTestCase):
    def setUp(self):
        # Mocking fake phone numbers does not always succeed
        super().setUp()
        self.client = APIClient()
        mock_resume = factories.UploadedFileFactory()
        mock_application = factories.ApplicationFactory(resume=mock_resume)
        self.mock_application = serializers.ApplicationSerializer(mock_application).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_applications(self):
        response = self.client.get('/applications/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def get_application_alternate_choice(self, choice, choices):
        alternate_choice = choice
        while alternate_choice == choice:
            alternate_choice = random.choice(choices)
        return alternate_choice

    def get_applications_with_filter(self, filter, search_term) -> str:
        return f"/applications/?{filter}={search_term}"

    def test_get_applications_filters(self):
        choices = [x[0] for x in models.ParticipationCapacity.choices]
        response = self.client.get(self.get_applications_with_filter(
            "participation_capacity", self.mock_application["participation_capacity"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_applications_with_filter(
            "participation_capacity", self.get_application_alternate_choice(
                self.mock_application['participation_capacity'], choices)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

        choices = [x[0] for x in models.ParticipationRole.choices]
        response = self.client.get(self.get_applications_with_filter(
            "participation_role", self.mock_application["participation_role"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_applications_with_filter(
            "participation_role", self.get_application_alternate_choice(
                self.mock_application['participation_role'], choices)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

        choices = [x[0] for x in models.ParticipationClass.choices]
        response = self.client.get(self.get_applications_with_filter(
            "participation_class", self.mock_application["participation_class"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_applications_with_filter(
            "participation_class", self.get_application_alternate_choice(
                self.mock_application['participation_class'], choices)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

        response = self.client.get(self.get_applications_with_filter(
            "email", self.mock_application["email"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_applications_with_filter(
            "email", f"fake{self.mock_application['email']}"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

    def test_get_applications_rsvp_filters(self):
        sent_application = factories.ApplicationFactory(
            resume=factories.UploadedFileFactory(),
            rsvp_email_sent_at=timezone.now(),
        )
        rsvp_application = factories.ApplicationFactory(
            resume=factories.UploadedFileFactory(),
        )
        attendee = factories.AttendeeFactory(application=rsvp_application)
        models.EventRsvp.objects.create(
            attendee=attendee,
            event=self.active_event,
            application=rsvp_application,
            participation_class=rsvp_application.participation_class,
            shirt_size=models.ShirtSize.M,
            us_visa_support_is_required=False,
            emergency_contact_name="Emergency Contact",
            personal_phone_number="+19048800020",
            emergency_contact_phone_number="+14072394137",
            emergency_contact_email=attendee.email,
            emergency_contact_relationship="Parent",
        )

        unsent_response = self.client.get('/applications/?rsvp_unsent=true')
        self.assertEqual(unsent_response.status_code, 200)
        unsent_ids = {application['id'] for application in unsent_response.json()}
        self.assertIn(self.mock_application['id'], unsent_ids)
        self.assertIn(str(rsvp_application.id), unsent_ids)
        self.assertNotIn(str(sent_application.id), unsent_ids)

        sent_response = self.client.get('/applications/?rsvp_unsent=false')
        self.assertEqual(sent_response.status_code, 200)
        sent_ids = {application['id'] for application in sent_response.json()}
        self.assertIn(str(sent_application.id), sent_ids)
        self.assertNotIn(self.mock_application['id'], sent_ids)
        self.assertNotIn(str(rsvp_application.id), sent_ids)

        has_rsvp_response = self.client.get('/applications/?has_rsvp=true')
        self.assertEqual(has_rsvp_response.status_code, 200)
        has_rsvp_ids = {application['id'] for application in has_rsvp_response.json()}
        self.assertIn(str(rsvp_application.id), has_rsvp_ids)
        self.assertNotIn(self.mock_application['id'], has_rsvp_ids)
        self.assertNotIn(str(sent_application.id), has_rsvp_ids)

        no_rsvp_response = self.client.get('/applications/?has_rsvp=false')
        self.assertEqual(no_rsvp_response.status_code, 200)
        no_rsvp_ids = {application['id'] for application in no_rsvp_response.json()}
        self.assertIn(self.mock_application['id'], no_rsvp_ids)
        self.assertIn(str(sent_application.id), no_rsvp_ids)
        self.assertNotIn(str(rsvp_application.id), no_rsvp_ids)

    def test_get_application(self):
        response = self.client.get(f"/applications/{self.mock_application['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_application["id"], response.json()["id"])

    def test_get_application_404(self):
        response = self.client.get(f"/applications/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_application(self):
        models.Application.objects.for_event(self.active_event).delete()
        mock_resume = factories.UploadedFileFactory()
        mock_application = copy.deepcopy(self.mock_application)
        del mock_application["id"]
        mock_application["resume"] = mock_resume.id
        response = self.client.post('/applications/', mock_application)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.mock_application["last_name"], response.json()["last_name"])
        self.assertNotEqual(self.mock_application["id"], response.json()["id"])

    def test_create_application_queues_confirmation_email(self):
        models.Application.objects.for_event(self.active_event).delete()
        mock_resume = factories.UploadedFileFactory()
        mock_application = copy.deepcopy(self.mock_application)
        del mock_application["id"]
        mock_application["resume"] = mock_resume.id

        with patch("infrastructure.models.sys.argv", ["manage.py"]), patch(
            "infrastructure.services.email_queue.send_application_confirmation_email"
        ) as mock_task:
            response = self.client.post('/applications/', mock_application)

        self.assertEqual(response.status_code, 201)
        mock_task.assert_called_once_with(response.json()["id"])

    def test_create_duplicate_application_email_duplicate_forms(self):
        mock_resume = factories.UploadedFileFactory()
        mock_application = copy.deepcopy(self.mock_application)
        mock_application["email"] = f"{self.mock_application['email']}"
        mock_application["resume"] = mock_resume.id
        response = self.client.post('/applications/', mock_application)
        self.assertEqual(response.status_code, 400)

    def test_create_duplicate_application_email_unique_forms(self):
        mock_resume = factories.UploadedFileFactory()
        mock_application = copy.deepcopy(self.mock_application)
        mock_application["email"] = f"{self.mock_application['email']}updated"
        mock_application["resume"] = mock_resume.id
        response = self.client.post('/applications/', mock_application)
        self.assertEqual(response.status_code, 201)

    def test_partial_update_application(self):
        mock_application = copy.deepcopy(self.mock_application)
        new_last_name = f"{self.mock_application['last_name']}partially_updated"
        mock_application["last_name"] = new_last_name
        response = self.client.patch(
            f"/applications/{mock_application['id']}/", {"last_name": new_last_name})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_last_name, response.json()["last_name"])
        self.assertNotEqual(self.mock_application["last_name"], response.json()["last_name"])


@keycloak_test
class UploadedFileTests(EventTestCase):
    def setUp(self):
        self.filename = "test_file.pdf"
        self.client = APIClient()
        self.file_path = f"{settings.MEDIA_ROOT}/{self.filename}"

        os.makedirs(settings.MEDIA_ROOT, exist_ok=True)

        with open(self.file_path, "wb") as f:
            self.file_data = b"Test data"
            f.write(self.file_data)

    def tearDown(self):
        os.remove(self.file_path)
        setup_test_data.delete_all()

    def test_create_uploaded_file(self):
        with open(self.file_path, "rb") as f:
            response = self.client.post(
                "/uploaded_files/",
                files={self.filename, self.file_path},
                data=encode_multipart(
                    data=dict(file=f, name=self.filename), boundary=BOUNDARY
                ), content_type=MULTIPART_CONTENT
            )
        self.assertEqual(response.status_code, 201)
        with open(
            f"{settings.MEDIA_ROOT}/{response.json()['id']}/{self.filename}", "rb"
        ) as f:
            self.assertEqual(self.file_data, f.read())

    def test_get_uploaded_file(self):
        uploaded_file = serializers.FileUploadSerializer(
            factories.UploadedFileFactory()).data
        response = self.client.get(f"/uploaded_files/{uploaded_file['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(uploaded_file["id"], response.json()["id"])

    def test_delete_uploaded_file(self):
        uploaded_file = factories.UploadedFileFactory()
        file_path = uploaded_file.file.path
        self.assertTrue(os.path.exists(file_path))
        response = self.client.delete(f"/uploaded_files/{uploaded_file.id}/")
        self.assertEqual(response.status_code, 204)
        # The post_delete signal removes the stored file (its parent dir remains).
        self.assertFalse(os.path.exists(file_path))


@keycloak_test
class WorkshopTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.location = factories.LocationFactory(room=models.Location.Room.ATLANTIS)
        factories.LocationFactory(room=models.Location.Room.MAIN_HALL)
        group = factories.GroupFactory()
        mock_attendees = [
            factories.AttendeeFactory(
                application=factories.ApplicationFactory(
                    resume=factories.UploadedFileFactory(),
                )
            ) for _ in range(
                setup_test_data.TEAM_SIZE + 1)]
        [mock_attendee.groups.set([group]) for mock_attendee in mock_attendees]
        self.mock_attendees = [
            serializers.AttendeeSerializer(mock_attendee).data
            for mock_attendee in mock_attendees
        ]
        mock_skills = []
        for _ in range(setup_test_data.NUMBER_OF_SKILLS):
            skill = factories.SkillFactory()
            skill.name = skill.name.lower().replace(
                " ", "_").replace("-", "_").replace(",", "")
            skill.save()
            mock_skills.append(skill)
        self.mock_skills = [
            serializers.SkillSerializer(mock_skill).data for mock_skill in mock_skills
        ]
        mock_hardware_types = []
        for _ in range(setup_test_data.NUMBER_OF_HARDWARE_TYPES):
            hardware_type = factories.HardwareFactory()
            mock_hardware_types.append(hardware_type)
        self.mock_hardware_types = [
            serializers.SkillSerializer(mock_hardware_type).data
            for mock_hardware_type in mock_hardware_types
        ]
        mock_workshop = factories.WorkshopFactory(
            location=self.location,
            skills=random.sample(mock_skills, random.randint(1, 10)),
            hardware=random.sample(mock_hardware_types, random.randint(1, 10)),
        )
        self.mock_workshop = serializers.WorkshopSerializer(mock_workshop).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_workshops(self):
        response = self.client.get('/workshops/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def get_workshops_with_filter(self, filter, search_term) -> str:
        return f"/workshops/?{filter}={search_term}"

    def get_workshop_alternate_choice(self, original_choice, choices):
        choices_set = set(choices)
        choices_set.remove(original_choice)
        return random.choice(list(choices_set))

    def test_get_workshops_filters(self):
        response = self.client.get(self.get_workshops_with_filter(
            "datetime", self.mock_workshop["datetime"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_workshops_with_filter(
            "datetime", str(datetime.now())))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_workshops_with_filter(
            "location", self.mock_workshop["location"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        location_choices = [
            str(location["id"]) for location
            in models.Location.objects.for_event(
                event_context.get_current_event()
            ).all().values()
        ]
        response = self.client.get(self.get_workshops_with_filter(
            "location", self.get_workshop_alternate_choice(
                str(self.mock_workshop["location"]), location_choices
            )))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_workshops_with_filter(
            "location", "X"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["location"][0].code, "invalid")
        response = self.client.get(self.get_workshops_with_filter(
            "recommended_for", list(self.mock_workshop["recommended_for"])[0]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_workshops_with_filter(
            "recommended_for", str(uuid.uuid4())))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["recommended_for"][0].code, "invalid_choice")
        response = self.client.get(self.get_workshops_with_filter(
            "hardware", random.choice(self.mock_workshop["hardware"])))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        mock_hardware_type = factories.HardwareFactory()
        response = self.client.get(self.get_workshops_with_filter(
            "hardware", mock_hardware_type.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

    def test_get_workshop(self):
        response = self.client.get(f"/workshops/{self.mock_workshop['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_workshop["id"], response.json()["id"])

    def test_get_workshop_404(self):
        response = self.client.get(f"/workshops/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_workshop(self):
        mock_workshop = serializers.WorkshopSerializer(
            models.Workshop.objects.for_event(
                event_context.get_current_event()
            ).get(pk=self.mock_workshop["id"])).data
        mock_workshop["name"] = f"{self.mock_workshop['name']}updated"
        response = self.client.post('/workshops/', mock_workshop)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(mock_workshop["name"], response.json()["name"])
        self.assertNotEqual(self.mock_workshop["id"], response.json()["id"])

    def test_partial_update_workshop(self):
        mock_workshop = serializers.WorkshopSerializer(
            models.Workshop.objects.for_event(
                event_context.get_current_event()
            ).get(pk=self.mock_workshop["id"])).data
        new_name = f"{self.mock_workshop['name']}updated"
        mock_workshop = copy.deepcopy(self.mock_workshop)
        new_name = f"{self.mock_workshop['name']}partially_updated"
        mock_workshop["name"] = new_name
        response = self.client.patch(
            f"/workshops/{mock_workshop['id']}/",
            {"name": new_name},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_name, response.json()["name"])
        self.assertNotEqual(self.mock_workshop["name"], response.json()["name"])

    def test_delete_workshop(self):
        mock_workshop = serializers.WorkshopSerializer(
            factories.WorkshopFactory()).data
        response = self.client.delete(f"/workshops/{mock_workshop['id']}/")
        self.assertEqual(response.status_code, 204)


@keycloak_test
class WorkshopAttendeeTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.location = factories.LocationFactory(room=models.Location.Room.MAIN_HALL)
        group = factories.GroupFactory()
        mock_attendees = [
            factories.AttendeeFactory(
                application=factories.ApplicationFactory(
                    resume=factories.UploadedFileFactory()
                )
            ) for _ in range(
                setup_test_data.TEAM_SIZE + 1)]
        [mock_attendee.groups.set([group]) for mock_attendee in mock_attendees]
        mock_attendee = random.choice(mock_attendees)
        self.mock_attendees = [
            serializers.AttendeeSerializer(mock_attendee).data
            for mock_attendee in mock_attendees
        ]
        self.mock_attendee = serializers.AttendeeSerializer(mock_attendee)
        mock_skills = []
        for _ in range(setup_test_data.NUMBER_OF_SKILLS):
            skill = factories.SkillFactory()
            skill.name = skill.name.lower().replace(
                " ", "_").replace("-", "_").replace(",", "")
            skill.save()
            mock_skills.append(skill)
        self.mock_skills = [
            serializers.SkillSerializer(mock_skill).data for mock_skill in mock_skills
        ]
        mock_hardware_types = []
        for _ in range(setup_test_data.NUMBER_OF_HARDWARE_TYPES):
            hardware_type = factories.HardwareFactory()
            mock_hardware_types.append(hardware_type)
        self.mock_hardware_types = [
            serializers.SkillSerializer(mock_hardware_type).data
            for mock_hardware_type in mock_hardware_types
        ]
        mock_workshop = factories.WorkshopFactory(
            location=self.location,
            skills=random.sample(mock_skills, random.randint(1, 10)),
            hardware=random.sample(mock_hardware_types, random.randint(1, 10)),
        )
        self.mock_workshop = serializers.WorkshopSerializer(mock_workshop).data
        mock_workshop_attendee = factories.WorkshopAttendeeFactory(
            workshop=mock_workshop, attendee=mock_attendee
        )
        self.mock_workshop_attendee = serializers.WorkshopAttendeeSerializer(
            mock_workshop_attendee).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_workshop_attendees(self):
        response = self.client.get('/workshopattendees/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def get_workshop_attendees_with_filter(self, filter, search_term) -> str:
        return f"/workshopattendees/?{filter}={search_term}"

    def get_workshop_attendee_alternate_choice(self, original_choice, choices):
        choices_set = set(choices)
        choices_set.remove(original_choice)
        return random.choice(list(choices_set))

    def test_get_workshop_attendees_filters(self):
        response = self.client.get(self.get_workshop_attendees_with_filter(
            "workshop", self.mock_workshop_attendee["workshop"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        factories.WorkshopFactory()
        workshop_choices = [
            str(workshop["id"]) for workshop
            in models.Workshop.objects.for_event(
                event_context.get_current_event()
            ).values()
        ]
        response = self.client.get(self.get_workshop_attendees_with_filter(
            "workshop", self.get_workshop_attendee_alternate_choice(
                str(self.mock_workshop_attendee["workshop"]), workshop_choices
            )))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_workshop_attendees_with_filter(
            "attendee", self.mock_workshop_attendee["attendee"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_workshop_attendees_with_filter(
            "attendee", self.get_workshop_attendee_alternate_choice(
                str(self.mock_workshop_attendee["attendee"]),
                [x["id"] for x in self.mock_attendees]
            )))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_workshop_attendees_with_filter(
            "participation", self.mock_workshop_attendee["participation"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_workshop_attendees_with_filter(
            "participation", self.get_workshop_attendee_alternate_choice(
                str(self.mock_workshop_attendee["participation"]),
                [x[0] for x in models.WorkshopAttendee.Participation.choices]
            )))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

    def test_get_workshop_attendee(self):
        response = self.client.get(
            f"/workshopattendees/{self.mock_workshop_attendee['id']}/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_workshop_attendee["id"], response.json()["id"])

    def test_get_workshop_attendee_404(self):
        response = self.client.get(f"/workshopattendees/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_workshop_attendee(self):
        mock_workshop_attendee = serializers.WorkshopAttendeeSerializer(
            models.WorkshopAttendee.objects.for_event(
                event_context.get_current_event()
            ).get(pk=self.mock_workshop_attendee["id"])).data
        participation = self.get_workshop_attendee_alternate_choice(
            self.mock_workshop_attendee["participation"],
            [x[0] for x in models.WorkshopAttendee.Participation.choices]
        )
        mock_workshop_attendee["participation"] = participation
        response = self.client.post('/workshopattendees/', mock_workshop_attendee)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            mock_workshop_attendee["participation"],
            response.json()["participation"]
        )
        self.assertNotEqual(self.mock_workshop_attendee["id"], response.json()["id"])

    def test_partial_update_workshop_attendee(self):
        mock_workshop_attendee = serializers.WorkshopAttendeeSerializer(
            models.WorkshopAttendee.objects.for_event(
                event_context.get_current_event()
            ).get(pk=self.mock_workshop_attendee["id"])).data
        new_participation = self.get_workshop_attendee_alternate_choice(
            self.mock_workshop_attendee["participation"],
            [x[0] for x in models.WorkshopAttendee.Participation.choices]
        )
        mock_workshop_attendee = copy.deepcopy(self.mock_workshop_attendee)
        mock_workshop_attendee["participation"] = new_participation
        response = self.client.patch(
            f"/workshopattendees/{mock_workshop_attendee['id']}/",
            {"participation": new_participation}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_participation, response.json()["participation"])
        self.assertNotEqual(
            self.mock_workshop_attendee["participation"],
            response.json()["participation"]
        )

    def test_delete_workshop(self):
        mock_workshop_atttendee = serializers.WorkshopAttendeeSerializer(
            factories.WorkshopAttendeeFactory()).data
        response = self.client.delete(
            f"/workshopattendees/{mock_workshop_atttendee['id']}/"
        )
        self.assertEqual(response.status_code, 204)


@keycloak_test
class AttendeeRSVPTests(EventTestCase):
    def setUp(self):
        super().setUp()
        # Mocking fake phone numbers does not always succeed
        self.client = APIClient()
        factories.GroupFactory()
        mock_resume = factories.UploadedFileFactory()
        mock_application = factories.ApplicationFactory(resume=mock_resume)
        self.mock_application = serializers.ApplicationSerializer(mock_application).data
        mock_attendee = factories.AttendeeFactory(application=mock_application)
        self.mock_attendee_model = mock_attendee
        self.mock_attendee = serializers.AttendeeSerializer(mock_attendee).data
        self.mock_attendee_detail = serializers.AttendeeRSVPSerializer(
            mock_attendee
        ).data
        self.mock_attendee_create = serializers.AttendeeRSVPCreateSerializer(
            mock_attendee
        ).data

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_get_rsvps(self):
        response = self.client.get('/rsvps/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)

    def get_rsvp_alternate_choice(self, choice, choices):
        alternate_choice = choice
        while alternate_choice == choice:
            alternate_choice = random.choice(choices)
        return alternate_choice

    def get_rsvps_with_filter(self, filter, search_term) -> str:
        return f"/rsvps/?{filter}={search_term}"

    def test_get_rsvps_filters(self):
        response = self.client.get(self.get_rsvps_with_filter(
            "first_name", self.mock_attendee["first_name"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_rsvps_with_filter(
            "first_name", str(uuid.uuid4())))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_rsvps_with_filter(
            "last_name", self.mock_attendee["last_name"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_rsvps_with_filter(
            "last_name", str(uuid.uuid4())))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_rsvps_with_filter(
            "communications_platform_username",
            self.mock_attendee["communications_platform_username"])
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_rsvps_with_filter(
            "communications_platform_username", str(uuid.uuid4())))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get(self.get_rsvps_with_filter(
            "email", self.mock_attendee["email"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_rsvps_with_filter(
            "email", str(uuid.uuid4())))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        choices = [x[0] for x in models.ParticipationClass.choices]
        response = self.client.get(self.get_rsvps_with_filter(
            "participation_class", self.mock_attendee["participation_class"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_rsvps_with_filter(
            "participation_class", self.get_rsvp_alternate_choice(
                self.mock_attendee['participation_class'], choices)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        choices = [x[0] for x in models.ParticipationRole.choices]
        response = self.client.get(self.get_rsvps_with_filter(
            "participation_role", self.mock_attendee["participation_role"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_rsvps_with_filter(
            "participation_role", self.get_rsvp_alternate_choice(
                self.mock_attendee['participation_role'], choices)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)
        response = self.client.get("/rsvps/?checked_in_at__isnull")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        response = self.client.get(self.get_rsvps_with_filter(
            "checked_in_at", str(datetime.now())))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 0)

    def test_get_rsvp(self):
        response = self.client.get(f"/rsvps/{self.mock_attendee['id']}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_attendee["id"], response.json()["id"])

    def test_get_application_404(self):
        response = self.client.get(f"/rsvps/{str(uuid.uuid4())}/")
        self.assertEqual(response.status_code, 404)

    def test_create_rsvp(self):
        models.Attendee.objects.all().delete()
        mock_sponsor_handler = serializers.AttendeeSerializer(
            factories.AttendeeFactory(application=None)
        ).data
        mock_attendee = copy.deepcopy(self.mock_attendee)
        del mock_attendee["id"]
        mock_attendee["application"] = self.mock_application["id"]
        mock_attendee["dietary_restrictions"] = [
            models.DietaryRestrictions.GLUTEN_FREE.value,
            models.DietaryRestrictions.KOSHER.value
        ]
        mock_attendee["dietary_allergies"] = [
            models.DietaryAllergies.DAIRY.value,
            models.DietaryAllergies.NUT.value
        ]
        mock_attendee["us_visa_support_is_required"] = False
        mock_attendee["emergency_contact_name"] = str(uuid.uuid4())
        mock_attendee["under_18_by_date"] = False
        mock_attendee["personal_phone_number"] = "+19048800020"
        mock_attendee["emergency_contact_phone_number"] = "+14072394137"
        mock_attendee["emergency_contact_email"] = self.mock_attendee_model.email
        mock_attendee["emergency_contact_relationship"] = str(uuid.uuid4())
        mock_attendee["sponsor_handler"] = mock_sponsor_handler["id"]
        response = self.client.post('/rsvps/', mock_attendee)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            str(self.mock_attendee_model.application.id),
            response.json()["application"]
        )
        self.assertEqual(
            self.mock_application["last_name"],
            response.json()["last_name"]
        )
        self.assertNotEqual(self.mock_attendee["id"], response.json()["id"])

    def test_create_rsvp_application_not_exists(self):
        models.Attendee.objects.all().delete()
        mock_attendee = copy.deepcopy(self.mock_attendee)
        del mock_attendee["id"]
        mock_attendee["application"] = str(uuid.uuid4())
        response = self.client.post('/rsvps/', mock_attendee)
        self.assertEqual(response.status_code, 400)

    def test_existing_email_without_application_returns_existing_attendee(self):
        request = SimpleNamespace(data={"email": self.mock_attendee_model.email.upper()})
        attendee = get_or_create_attendee_from_request(request)
        self.assertEqual(attendee.id, self.mock_attendee_model.id)
        self.assertEqual(attendee.first_name, self.mock_attendee_model.first_name)

    def test_partial_update_rsvp(self):
        mock_attendee = copy.deepcopy(self.mock_attendee)
        new_last_name = f"{self.mock_attendee['last_name']}partially_updated"
        mock_attendee["last_name"] = new_last_name
        response = self.client.patch(
            f"/rsvps/{mock_attendee['id']}/", {"last_name": new_last_name})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(new_last_name, response.json()["last_name"])
        self.assertNotEqual(
            self.mock_attendee["last_name"],
            response.json()["last_name"]
        )

    def test_handle_user_rsvp_queues_confirmation_email(self):
        with patch(
            "infrastructure.keycloak.KeycloakClient._get_authentication_token"
        ), patch(
            "infrastructure.keycloak.KeycloakClient._ensure_authentication_account",
            return_value="temp-password",
        ), patch(
            "infrastructure.keycloak.KeycloakClient.assign_authentication_roles"
        ) as mock_assign_roles, patch(
            "infrastructure.keycloak.send_rsvp_confirmation_email"
        ) as mock_task:
            client = keycloak.KeycloakClient()
            client.handle_user_rsvp(
                self.mock_attendee_model,
                self.mock_attendee_model.participation_class,
            )

        mock_assign_roles.assert_called_once_with(
            self.mock_attendee_model,
            self.mock_attendee_model.participation_class,
        )
        mock_task.assert_called_once_with(
            str(self.mock_attendee_model.id),
            self.mock_attendee_model.participation_class,
            "temp-password",
        )


@keycloak_test
class EventIsolationTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.event1 = self.active_event
        self.event2 = factories.EventFactory(name="Event 2", is_active=False)

    def test_team_isolation(self):
        team1 = factories.TeamFactory(event=self.event1, name="Team 1")
        team2 = factories.TeamFactory(event=self.event2, name="Team 2")

        event1_teams = models.Team.objects.for_event(self.event1).all()
        self.assertEqual(event1_teams.count(), 1)
        self.assertEqual(event1_teams.first(), team1)

        event2_teams = models.Team.objects.for_event(self.event2).all()
        self.assertEqual(event2_teams.count(), 1)
        self.assertEqual(event2_teams.first(), team2)

    def test_project_isolation(self):
        team1 = factories.TeamFactory(event=self.event1)
        team2 = factories.TeamFactory(event=self.event2)
        project1 = factories.ProjectFactory(event=self.event1, name="Project 1", team=team1)
        project2 = factories.ProjectFactory(event=self.event2, name="Project 2", team=team2)

        event1_projects = models.Project.objects.for_event(self.event1).all()
        self.assertEqual(event1_projects.count(), 1)
        self.assertEqual(event1_projects.first(), project1)

        event2_projects = models.Project.objects.for_event(self.event2).all()
        self.assertEqual(event2_projects.count(), 1)
        self.assertEqual(event2_projects.first(), project2)

    def test_hardware_request_isolation(self):
        attendee1 = factories.AttendeeFactory()
        attendee2 = factories.AttendeeFactory()
        hardware1 = factories.HardwareFactory(event=self.event1)
        hardware2 = factories.HardwareFactory(event=self.event2)

        hr1 = factories.HardwareRequestFactory(
            event=self.event1, hardware=hardware1, requester=attendee1
        )
        hr2 = factories.HardwareRequestFactory(
            event=self.event2, hardware=hardware2, requester=attendee2
        )

        event1_requests = models.HardwareRequest.objects.for_event(self.event1).all()
        self.assertEqual(event1_requests.count(), 1)
        self.assertEqual(event1_requests.first(), hr1)

        event2_requests = models.HardwareRequest.objects.for_event(self.event2).all()
        self.assertEqual(event2_requests.count(), 1)
        self.assertEqual(event2_requests.first(), hr2)


@keycloak_test
class EventRsvpAttendeeOptionsTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.attendee = factories.AttendeeFactory()
        self.rsvp = models.EventRsvp.objects.create(
            attendee=self.attendee,
            event=self.active_event,
            participation_class=models.ParticipationClass.PARTICIPANT,
            shirt_size=models.ShirtSize.M,
            us_visa_support_is_required=False,
            emergency_contact_name="Emergency Contact",
            personal_phone_number="+19048800020",
            emergency_contact_phone_number="+14072394137",
            emergency_contact_email=self.attendee.email,
            emergency_contact_relationship="Parent",
        )

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def test_returns_200_with_correct_shape(self):
        response = self.client.get('/eventrsvps/attendee-options/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        item = data[0]
        self.assertIn('id', item)
        self.assertIn('first_name', item)
        self.assertIn('last_name', item)
        self.assertIn('checked_in_at', item)
        self.assertEqual(str(self.attendee.id), item['id'])
        self.assertEqual(self.attendee.first_name, item['first_name'])
        self.assertEqual(self.attendee.last_name, item['last_name'])
        self.assertIsNone(item['checked_in_at'])

    def test_does_not_include_pii_fields(self):
        response = self.client.get('/eventrsvps/attendee-options/')
        self.assertEqual(response.status_code, 200)
        item = response.json()[0]
        self.assertNotIn('email', item)
        self.assertNotIn('profile_image', item)
        self.assertNotIn('application', item)
        self.assertNotIn('dietary_restrictions', item)

    def test_event_isolation(self):
        other_event = factories.EventFactory(is_active=False)
        other_attendee = factories.AttendeeFactory()
        models.EventRsvp.objects.create(
            attendee=other_attendee,
            event=other_event,
            participation_class=models.ParticipationClass.PARTICIPANT,
            shirt_size=models.ShirtSize.M,
            us_visa_support_is_required=False,
            emergency_contact_name="Contact",
            personal_phone_number="+19048800020",
            emergency_contact_phone_number="+14072394137",
            emergency_contact_email=other_attendee.email,
            emergency_contact_relationship="Friend",
        )
        response = self.client.get('/eventrsvps/attendee-options/')
        self.assertEqual(response.status_code, 200)
        # Should only return the RSVP for the active event, not the other event's RSVP
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(str(self.attendee.id), response.json()[0]['id'])


@keycloak_test
class AttendeePreferenceAuthTests(EventTestCase):
    """Attendees may only read or change preferences they created."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.owner = factories.AttendeeFactory()
        self.other = factories.AttendeeFactory()
        self.preferee = factories.AttendeeFactory()
        self.preference = models.AttendeePreference.objects.create(
            event=self.active_event,
            preferer=self.owner,
            preferee=self.preferee,
            preference=models.AttendeePreference.Preference.TBD,
        )
        self.url = f'/attendeepreferences/{self.preference.id}/'

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def as_attendee(self, attendee):
        return {
            'HTTP_AUTHORIZATION': attendee.authentication_id,
            'HTTP_X_TEST_ROLES': KeycloakRoles.ATTENDEE,
        }

    def preference_exists(self):
        return models.AttendeePreference.objects.filter(id=self.preference.id).exists()

    def test_attendee_cannot_delete_another_attendees_preference(self):
        response = self.client.delete(self.url, **self.as_attendee(self.other))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.preference_exists())

    def test_attendee_can_delete_own_preference(self):
        response = self.client.delete(self.url, **self.as_attendee(self.owner))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(self.preference_exists())

    def test_admin_can_delete_any_preference(self):
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(self.preference_exists())

    def test_attendee_cannot_retrieve_another_attendees_preference(self):
        response = self.client.get(self.url, **self.as_attendee(self.other))
        self.assertEqual(response.status_code, 403)

    def test_attendee_cannot_update_another_attendees_preference(self):
        response = self.client.patch(
            self.url,
            {'preference': models.AttendeePreference.Preference.YAY},
            format='json',
            **self.as_attendee(self.other),
        )
        self.assertEqual(response.status_code, 403)
        self.preference.refresh_from_db()
        self.assertEqual(self.preference.preference, models.AttendeePreference.Preference.TBD)



class TeamFormationTestCase(EventTestCase):
    """Shared people for the team-formation directory and connection tests."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.me, self.my_rsvp = self.make_person()
        self.dev, self.dev_rsvp = self.make_person(
            first_name='Ada', role=models.ParticipationRole.DEVELOPER,
            listed=True, visible=['bio', 'email', 'photo'],
        )
        self.designer, self.designer_rsvp = self.make_person(
            first_name='Grace', role=models.ParticipationRole.DESIGNER, listed=True,
        )
        self.mentor, self.mentor_rsvp = self.make_person(
            first_name='Mentor', participation_class=models.ParticipationClass.MENTOR,
            listed=True,
        )
        self.unlisted, self.unlisted_rsvp = self.make_person(first_name='Quiet', listed=False)
        self.undecided, self.undecided_rsvp = self.make_person(first_name='Undecided')
        self.team = factories.TeamFactory(name='Holo', attendees=[self.designer])

    def tearDown(self):
        setup_test_data.delete_all()
        super().tearDown()

    def make_person(self, first_name=None, role=models.ParticipationRole.SPECIALIST,
                    participation_class=models.ParticipationClass.PARTICIPANT,
                    listed=None, visible=None, overrides=None, event=None):
        # application=None: the factory otherwise reuses a random accepted
        # application, which collides with the one attached to the RSVP below.
        attendee = factories.AttendeeFactory(
            application=None, **({'first_name': first_name} if first_name else {})
        )
        rsvp = models.EventRsvp.objects.create(
            attendee=attendee,
            event=event or self.active_event,
            application=factories.ApplicationFactory(resume=None),
            participation_class=participation_class,
            participation_role=role,
            communication_platform_username='discord-' + attendee.username[:20],
            shirt_size=models.ShirtSize.M,
            us_visa_support_is_required=False,
            emergency_contact_name='Emergency Contact',
            personal_phone_number='+19048800020',
            emergency_contact_phone_number='+14072394137',
            emergency_contact_email='emergency@example.com',
            emergency_contact_relationship='Parent',
            directory_listed=listed,
            profile_visible_fields=visible or [],
            profile_overrides=overrides or {},
        )
        return attendee, rsvp

    def as_attendee(self, attendee):
        return {
            'HTTP_AUTHORIZATION': attendee.authentication_id,
            'HTTP_X_TEST_ROLES': KeycloakRoles.ATTENDEE,
        }

    # The directory is empty without a search or filter, so "everyone" is a
    # filter matching every participation class used in these tests.
    EVERYONE = '?participation_class=P,M'

    def directory(self, query=EVERYONE):
        response = self.client.get(f'/team-formation/directory/{query}', **self.as_attendee(self.me))
        self.assertEqual(response.status_code, 200)
        return {item['first_name']: item for item in response.json()['results']}

    def connections(self, query=''):
        response = self.client.get(f'/connections/{query}', **self.as_attendee(self.me))
        self.assertEqual(response.status_code, 200)
        return response.json()



@keycloak_test
class TeamFormationDirectoryTests(TeamFormationTestCase):
    """Directory, scan lookup and profile settings for team formation."""

    def test_directory_lists_only_listed_people_and_not_me(self):
        self.my_rsvp.directory_listed = True
        self.my_rsvp.save()
        self.assertEqual(set(self.directory()), {'Ada', 'Grace', 'Mentor'})

    def test_directory_card_only_contains_card_fields(self):
        card = self.directory()['Ada']
        self.assertEqual(set(card), set(serializers.DirectoryCardSerializer().fields))
        for private in ('emergency_contact_name', 'personal_phone_number', 'shirt_size'):
            self.assertNotIn(private, card)

    def test_hidden_fields_are_null_and_visible_fields_are_shown(self):
        card = self.directory()['Ada']
        self.assertEqual(card['bio'], self.dev.bio)
        self.assertEqual(card['email'], self.dev.email)
        self.assertIsNone(card['discord'])
        self.assertIsNone(card['portfolio'])
        self.assertIsNone(card['secondary_portfolio'])

    def test_overrides_replace_source_values_without_changing_them(self):
        self.dev_rsvp.profile_overrides = {'bio': 'Shader wizard'}
        self.dev_rsvp.save()
        self.assertEqual(self.directory()['Ada']['bio'], 'Shader wizard')
        self.dev.refresh_from_db()
        self.assertNotEqual(self.dev.bio, 'Shader wizard')

    def test_listed_people_always_show_role_and_team_status(self):
        cards = self.directory()
        self.assertEqual(cards['Ada']['participation_role'], models.ParticipationRole.DEVELOPER)
        self.assertTrue(cards['Ada']['looking_for_team'])
        self.assertIsNone(cards['Ada']['team_name'])
        self.assertFalse(cards['Grace']['looking_for_team'])
        self.assertEqual(cards['Grace']['team_name'], 'Holo')
        self.assertIsNone(cards['Mentor']['looking_for_team'])

    def test_filter_by_participation_role(self):
        self.assertEqual(set(self.directory('?participation_role=A')), {'Grace'})
        self.assertEqual(set(self.directory('?participation_role=A,D')), {'Ada', 'Grace'})

    def test_role_is_never_shown_or_filtered_for_non_participants(self):
        self.mentor_rsvp.participation_role = models.ParticipationRole.DEVELOPER
        self.mentor_rsvp.profile_visible_fields = ['role']
        self.mentor_rsvp.save()
        self.assertIsNone(self.directory()['Mentor']['participation_role'])
        self.assertNotIn('Mentor', self.directory('?participation_role=D'))

    def test_filter_by_participation_class(self):
        self.assertEqual(set(self.directory('?participation_class=M')), {'Mentor'})

    def test_filter_by_looking_for_team(self):
        self.assertEqual(set(self.directory('?looking_for_team=true')), {'Ada'})
        self.assertEqual(set(self.directory('?looking_for_team=false')), {'Grace'})

    def test_search_by_name(self):
        self.assertEqual(set(self.directory('?search=gra')), {'Grace'})

    def test_directory_is_empty_without_a_search_or_filter(self):
        for query in ('', '?search=', '?search=%20%20', '?participation_role=&looking_for_team='):
            data = self.client.get(
                f'/team-formation/directory/{query}', **self.as_attendee(self.me)
            ).json()
            self.assertEqual((data['count'], data['results']), (0, []), query)

    def test_directory_is_paginated(self):
        for i in range(3):
            self.make_person(first_name=f'Zed{i}', listed=True)
        first = self.client.get(
            f'/team-formation/directory/{self.EVERYONE}&page_size=4', **self.as_attendee(self.me)
        ).json()
        self.assertEqual(first['count'], 6)
        self.assertEqual(len(first['results']), 4)
        self.assertIsNotNone(first['next'])
        rest = self.directory(f'{self.EVERYONE}&page_size=4&page=2')
        self.assertEqual(set(rest), {'Zed1', 'Zed2'})

    def test_cards_show_whether_i_already_connected(self):
        models.AttendeePreference.objects.create(
            event=self.active_event, preferer=self.me, preferee=self.dev,
        )
        cards = self.directory()
        self.assertTrue(cards['Ada']['connected'])
        self.assertFalse(cards['Grace']['connected'])
        scanned = self.client.get(
            f'/team-formation/people/{self.dev.id}/', **self.as_attendee(self.me)
        ).json()
        self.assertTrue(scanned['connected'])

    def test_directory_is_scoped_to_the_active_event(self):
        other_event = factories.EventFactory(is_active=False)
        self.make_person(first_name='Elsewhere', listed=True, event=other_event)
        self.assertNotIn('Elsewhere', self.directory())

    # Scan lookup

    def test_scanning_an_unlisted_person_shows_name_and_class_only(self):
        response = self.client.get(
            f'/team-formation/people/{self.unlisted.id}/', **self.as_attendee(self.me)
        )
        self.assertEqual(response.status_code, 200)
        card = response.json()
        self.assertEqual(card['first_name'], 'Quiet')
        self.assertEqual(card['participation_class'], models.ParticipationClass.PARTICIPANT)
        for field in ('participation_role', 'looking_for_team', 'team_name', 'bio', 'email',
                      'discord', 'portfolio', 'secondary_portfolio', 'photo_url'):
            self.assertIsNone(card[field], field)

    def test_scanning_shows_role_when_made_visible(self):
        self.unlisted_rsvp.profile_visible_fields = ['role', 'discord']
        self.unlisted_rsvp.save()
        card = self.client.get(
            f'/team-formation/people/{self.unlisted.id}/', **self.as_attendee(self.me)
        ).json()
        self.assertEqual(card['participation_role'], models.ParticipationRole.SPECIALIST)
        self.assertEqual(card['discord'], self.unlisted_rsvp.communication_platform_username)

    def test_scanning_someone_not_at_the_event_is_404(self):
        response = self.client.get(
            f'/team-formation/people/{uuid.uuid4()}/', **self.as_attendee(self.me)
        )
        self.assertEqual(response.status_code, 404)

    # Profile settings

    def test_profile_starts_undecided_with_source_values(self):
        response = self.client.get('/team-formation/profile/me/', **self.as_attendee(self.me))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsNone(data['directory_listed'])
        self.assertEqual(data['visible_fields'], [])
        self.assertEqual(data['overrides'], {})
        self.assertEqual(data['source_values']['email'], self.me.email)
        self.assertEqual(data['source_values']['portfolio'], self.my_rsvp.application.portfolio)
        # The preview card shows everything, but only to its owner.
        self.assertEqual(data['full_card']['email'], self.me.email)
        self.assertEqual(data['full_card']['participation_role'], models.ParticipationRole.SPECIALIST)
        self.assertTrue(data['full_card']['looking_for_team'])
        self.assertFalse(data['full_card']['directory_listed'])

    def test_patch_profile(self):
        response = self.client.patch('/team-formation/profile/me/', {
            'directory_listed': True,
            'visible_fields': ['bio', 'portfolio', 'bio'],
            'overrides': {'bio': 'Hi!', 'discord': ''},
        }, format='json', **self.as_attendee(self.me))
        self.assertEqual(response.status_code, 200, response.content)
        self.my_rsvp.refresh_from_db()
        self.assertTrue(self.my_rsvp.directory_listed)
        self.assertEqual(self.my_rsvp.profile_visible_fields, ['bio', 'portfolio'])
        # An empty string is a deliberate "show nothing", not "use the RSVP value".
        self.assertEqual(self.my_rsvp.profile_overrides, {'bio': 'Hi!', 'discord': ''})

    def test_cleared_override_hides_value_but_missing_override_uses_source(self):
        self.dev_rsvp.profile_visible_fields = ['bio', 'email', 'discord']
        self.dev_rsvp.profile_overrides = {'email': '', 'discord': None}
        self.dev_rsvp.save()
        card = self.directory()['Ada']
        self.assertEqual(card['bio'], self.dev.bio)
        self.assertIsNone(card['email'])
        self.assertEqual(card['discord'], self.dev_rsvp.communication_platform_username)

    def test_patch_rejects_unknown_fields_and_overrides(self):
        for payload in (
            {'visible_fields': ['phone']},
            {'overrides': {'emergency_contact_name': 'x'}},
            {'overrides': {'portfolio': 'not a url'}},
            {'directory_listed': None},
        ):
            response = self.client.patch(
                '/team-formation/profile/me/', payload, format='json', **self.as_attendee(self.me)
            )
            self.assertEqual(response.status_code, 400, payload)

    def test_profile_without_rsvp_is_404(self):
        stranger = factories.AttendeeFactory(application=None)
        response = self.client.get('/team-formation/profile/me/', **self.as_attendee(stranger))
        self.assertEqual(response.status_code, 404)

    def test_current_user_payload_exposes_directory_choice(self):
        data = serializers.EventRsvpSummarySerializer(self.my_rsvp).data
        self.assertIn('directory_listed', data)
        self.assertIsNone(data['directory_listed'])

    def test_override_serializer_matches_overridable_fields(self):
        from infrastructure.services import team_directory
        expected = {f.value for f in team_directory.OVERRIDABLE_FIELDS}
        self.assertEqual(set(serializers.ProfileOverridesSerializer().fields), expected)
        self.assertEqual(set(serializers.ProfileSourceValuesSerializer().fields), expected)
        card_fields = set(serializers.ProfileCardSerializer().fields)
        self.assertTrue(expected <= card_fields)
        self.assertEqual(
            set(models.ShareableProfileField.values) - expected, {'photo', 'role'},
            'photo and role are shareable but not overridable',
        )


@keycloak_test
class ConnectionTests(TeamFormationTestCase):
    """Personal contacts: always scoped to the requesting attendee."""

    def add(self, attendee, as_who=None, **extra):
        return self.client.post(
            '/connections/', {'attendee': str(attendee.id), **extra},
            format='json', **self.as_attendee(as_who or self.me),
        )

    def test_add_by_scan_works_for_unlisted_people(self):
        response = self.add(self.unlisted, note='Met at lunch')
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual(data['note'], 'Met at lunch')
        self.assertEqual(data['person']['first_name'], 'Quiet')
        self.assertIsNone(data['person']['email'])
        pref = models.AttendeePreference.objects.for_event(self.active_event).get(id=data['id'])
        self.assertEqual(pref.preference, models.AttendeePreference.Preference.TBD)

    def test_adding_twice_returns_the_existing_connection(self):
        first = self.add(self.dev).json()
        second = self.add(self.dev)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()['id'], first['id'])
        self.assertEqual(
            models.AttendeePreference.objects.for_event(self.active_event)
            .filter(preferer=self.me, preferee=self.dev).count(), 1,
        )

    def test_cannot_add_yourself(self):
        self.assertEqual(self.add(self.me).status_code, 400)

    def test_cannot_add_someone_not_at_the_event(self):
        stranger = factories.AttendeeFactory(application=None)
        self.assertEqual(self.add(stranger).status_code, 400)

    def test_list_shows_only_my_connections_with_their_cards(self):
        self.add(self.dev)
        self.add(self.designer, as_who=self.unlisted)
        data = self.connections()['results']
        self.assertEqual([c['person']['first_name'] for c in data], ['Ada'])
        self.assertEqual(data[0]['person']['email'], self.dev.email)

    def test_cards_reflect_current_visibility(self):
        self.add(self.dev)
        self.dev_rsvp.profile_visible_fields = []
        self.dev_rsvp.directory_listed = False
        self.dev_rsvp.save()
        person = self.connections()['results'][0]['person']
        self.assertIsNone(person['email'])
        self.assertIsNone(person['participation_role'])

    def test_list_is_paginated_newest_first(self):
        for person in (self.dev, self.designer, self.mentor):
            self.add(person)
        first = self.connections('?page_size=2')
        self.assertEqual(first['count'], 3)
        self.assertEqual([c['person']['first_name'] for c in first['results']], ['Mentor', 'Grace'])
        rest = self.connections('?page_size=2&page=2')['results']
        self.assertEqual([c['person']['first_name'] for c in rest], ['Ada'])

    def test_search_matches_name_or_note(self):
        self.add(self.dev, note='Unity booth')
        self.add(self.designer)
        names = lambda q: {c['person']['first_name'] for c in self.connections(q)['results']}
        self.assertEqual(names('?search=grace'), {'Grace'})
        self.assertEqual(names('?search=unity'), {'Ada'})
        self.assertEqual(names(''), {'Ada', 'Grace'})

    def test_update_note(self):
        connection = self.add(self.dev).json()
        response = self.client.patch(
            f"/connections/{connection['id']}/", {'note': 'Unity booth'},
            format='json', **self.as_attendee(self.me),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['note'], 'Unity booth')

    def test_cannot_change_or_delete_someone_elses_connection(self):
        connection = self.add(self.dev).json()
        url = f"/connections/{connection['id']}/"
        other = self.as_attendee(self.unlisted)
        self.assertEqual(self.client.patch(url, {'note': 'x'}, format='json', **other).status_code, 404)
        self.assertEqual(self.client.delete(url, **other).status_code, 404)
        self.assertTrue(models.AttendeePreference.objects.for_event(self.active_event)
                        .filter(id=connection['id']).exists())

    def test_delete_my_connection(self):
        connection = self.add(self.dev).json()
        response = self.client.delete(f"/connections/{connection['id']}/", **self.as_attendee(self.me))
        self.assertEqual(response.status_code, 204)
        self.assertFalse(models.AttendeePreference.objects.for_event(self.active_event)
                         .filter(id=connection['id']).exists())


class AttendeePreferenceDedupeMigrationTests(TransactionTestCase):
    """0069 collapses duplicate connections before adding the unique constraint."""
    before = [('infrastructure', '0068_event_max_team_technology_tracks_and_more')]
    after = [('infrastructure', '0069_team_formation_directory')]

    def test_duplicates_collapse_keeping_explicit_preference(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        old_apps = executor.loader.project_state(self.before).apps
        Event = old_apps.get_model('infrastructure', 'Event')
        Attendee = old_apps.get_model('infrastructure', 'Attendee')
        Preference = old_apps.get_model('infrastructure', 'AttendeePreference')

        event = Event.objects.create(name='Dedupe', start_date='2027-01-01', end_date='2027-01-02')
        a, b, c = (
            Attendee.objects.create(username=f'u{i}', email=f'u{i}@example.com',
                                    us_visa_support_is_required=False,
                                    emergency_contact_name='x',
                                    emergency_contact_email='x@example.com',
                                    emergency_contact_relationship='x')
            for i in range(3)
        )
        Preference.objects.create(event=event, preferer=a, preferee=b, preference='T')
        Preference.objects.create(event=event, preferer=a, preferee=b, preference='Y')
        Preference.objects.create(event=event, preferer=a, preferee=b, preference='T')
        Preference.objects.create(event=event, preferer=a, preferee=c, preference='T')

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.after)
        new_apps = executor.loader.project_state(self.after).apps
        Preference = new_apps.get_model('infrastructure', 'AttendeePreference')

        kept = Preference.objects.filter(preferer_id=a.id, preferee_id=b.id)
        self.assertEqual(list(kept.values_list('preference', flat=True)), ['Y'])
        self.assertEqual(Preference.objects.filter(preferer_id=a.id, preferee_id=c.id).count(), 1)


class RsvpQuestionMigrationTests(TestCase):
    """Tests for RSVP configurable question seeding and legacy data migration."""

    def setUp(self):
        from datetime import datetime, timezone

        from infrastructure.rsvp_question_migration import (
            EVENT_2025_UUID,
            EVENT_2026_NAME,
            RSVP_QUESTIONS_2025,
            RSVP_QUESTIONS_2026,
            migrate_rsvp_responses,
            reverse_rsvp_question_migration,
            seed_rsvp_questions,
        )

        self.EVENT_2025_UUID = EVENT_2025_UUID
        self.EVENT_2026_NAME = EVENT_2026_NAME
        self.RSVP_QUESTIONS_2025 = RSVP_QUESTIONS_2025
        self.RSVP_QUESTIONS_2026 = RSVP_QUESTIONS_2026
        self.seed_rsvp_questions = seed_rsvp_questions
        self.migrate_rsvp_responses = migrate_rsvp_responses
        self.reverse_rsvp_question_migration = reverse_rsvp_question_migration

        self.event_2025 = models.Event.objects.get(id=EVENT_2025_UUID)
        self.event_2026 = models.Event.objects.create(
            name=EVENT_2026_NAME,
            start_date=datetime(2026, 1, 22, tzinfo=timezone.utc),
            end_date=datetime(2026, 1, 26, tzinfo=timezone.utc),
            timezone='America/New_York',
            is_active=True,
        )

    def _create_rsvp(self, event: models.Event, **fields) -> models.EventRsvp:
        attendee = factories.AttendeeFactory()
        defaults = {
            'attendee': attendee,
            'event': event,
            'participation_class': models.ParticipationClass.PARTICIPANT,
            'shirt_size': models.ShirtSize.M,
            'us_visa_support_is_required': False,
            'emergency_contact_name': 'Emergency Contact',
            'personal_phone_number': '+19048800020',
            'emergency_contact_phone_number': '+14072394137',
            'emergency_contact_email': attendee.email,
            'emergency_contact_relationship': 'Parent',
        }
        defaults.update(fields)
        return models.EventRsvp.objects.create(**defaults)

    def test_seed_creates_expected_questions_per_event(self):
        question_map_2025 = self.seed_rsvp_questions(
            self.event_2025,
            self.RSVP_QUESTIONS_2025,
        )
        question_map_2026 = self.seed_rsvp_questions(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
        )

        self.assertEqual(len(question_map_2025), 4)
        self.assertEqual(len(question_map_2026), 4)
        self.assertFalse(
            models.ConfigurableQuestion.objects.for_event(self.event_2025).filter(
                form_type=models.ConfigurableQuestion.FormType.RSVP,
                question_key='device_preference_ranked',
            ).exists()
        )
        self.assertFalse(
            models.ConfigurableQuestion.objects.for_event(self.event_2026).filter(
                form_type=models.ConfigurableQuestion.FormType.RSVP,
                question_key='breakthrough_hacks_interest',
            ).exists()
        )

    def test_migrate_2025_event_rsvp_responses(self):
        rsvp = self._create_rsvp(
            self.event_2025,
            loaner_headset_preference='META',
            breakthrough_hacks_interest='Interested in Galea',
            special_interest_track_one='Y',
            special_interest_track_two='N',
        )
        question_map = self.seed_rsvp_questions(
            self.event_2025,
            self.RSVP_QUESTIONS_2025,
        )
        migrated = self.migrate_rsvp_responses(
            self.event_2025,
            self.RSVP_QUESTIONS_2025,
            question_map,
        )

        self.assertEqual(migrated, 4)
        responses = models.RsvpQuestionResponse.objects.filter(rsvp=rsvp)
        self.assertEqual(responses.count(), 4)

        loaner_response = responses.get(question__question_key='loaner_headset_preference')
        self.assertEqual(loaner_response.selected_keys_snapshot, ['META'])
        self.assertIn('loaner headset', loaner_response.question_text_snapshot.lower())

        breakthrough_response = responses.get(
            question__question_key='breakthrough_hacks_interest'
        )
        self.assertEqual(breakthrough_response.text_response_snapshot, 'Interested in Galea')

    def test_migrate_2026_event_rsvp_responses(self):
        rsvp = self._create_rsvp(
            self.event_2026,
            loaner_headset_preference='APPLE_VISION_PRO',
            device_preference_ranked='Meta Quest 3, Pico',
            special_interest_track_one='Y',
            special_interest_track_two='N',
        )
        question_map = self.seed_rsvp_questions(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
        )
        migrated = self.migrate_rsvp_responses(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
            question_map,
        )

        self.assertEqual(migrated, 4)
        device_response = models.RsvpQuestionResponse.objects.get(
            rsvp=rsvp,
            question__question_key='device_preference_ranked',
        )
        self.assertEqual(
            device_response.text_response_snapshot,
            'Meta Quest 3, Pico',
        )

    def test_migrate_is_idempotent(self):
        rsvp = self._create_rsvp(
            self.event_2026,
            loaner_headset_preference='META',
            special_interest_track_one='Y',
        )
        question_map = self.seed_rsvp_questions(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
        )
        first_run = self.migrate_rsvp_responses(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
            question_map,
        )
        second_run = self.migrate_rsvp_responses(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
            question_map,
        )

        self.assertEqual(first_run, 2)
        self.assertEqual(second_run, 0)
        self.assertEqual(
            models.RsvpQuestionResponse.objects.filter(rsvp=rsvp).count(),
            2,
        )

    def test_unknown_loaner_choice_stores_raw_key(self):
        rsvp = self._create_rsvp(
            self.event_2026,
            loaner_headset_preference='BYOD',
        )
        question_map = self.seed_rsvp_questions(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
        )
        self.migrate_rsvp_responses(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
            question_map,
        )

        response = models.RsvpQuestionResponse.objects.get(
            rsvp=rsvp,
            question__question_key='loaner_headset_preference',
        )
        self.assertEqual(response.selected_keys_snapshot, ['BYOD'])
        self.assertEqual(response.selected_choices.count(), 0)

    def test_reverse_removes_rsvp_questions_and_responses(self):
        rsvp = self._create_rsvp(
            self.event_2026,
            loaner_headset_preference='META',
        )
        question_map = self.seed_rsvp_questions(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
        )
        self.migrate_rsvp_responses(
            self.event_2026,
            self.RSVP_QUESTIONS_2026,
            question_map,
        )

        self.reverse_rsvp_question_migration(self.event_2026)

        self.assertEqual(
            models.RsvpQuestionResponse.objects.filter(rsvp=rsvp).count(),
            0,
        )
        self.assertEqual(
            models.ConfigurableQuestion.objects.for_event(self.event_2026).filter(
                form_type=models.ConfigurableQuestion.FormType.RSVP,
            ).count(),
            0,
        )


@keycloak_test
class ApplicationQuestionListTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.application_question = models.ConfigurableQuestion.objects.create(
            event=self.active_event,
            form_type=models.ConfigurableQuestion.FormType.APPLICATION,
            question_key='theme_interest',
            question_text='Which theme interests you?',
            question_type=models.ConfigurableQuestion.QuestionType.SINGLE_CHOICE,
            order=1,
        )
        self.rsvp_question = models.ConfigurableQuestion.objects.create(
            event=self.active_event,
            form_type=models.ConfigurableQuestion.FormType.RSVP,
            question_key='shirt_size',
            question_text='What is your shirt size?',
            question_type=models.ConfigurableQuestion.QuestionType.SINGLE_CHOICE,
            order=1,
        )

    def test_list_defaults_to_application_questions(self):
        response = self.client.get(
            '/applicationquestions/',
            {'event': str(self.active_event.id)},
        )

        self.assertEqual(response.status_code, 200)
        question_keys = [item['question_key'] for item in response.json()]
        self.assertEqual(question_keys, ['theme_interest'])

    def test_list_filters_by_form_type(self):
        response = self.client.get(
            '/applicationquestions/',
            {
                'event': str(self.active_event.id),
                'form_type': models.ConfigurableQuestion.FormType.RSVP,
            },
        )

        self.assertEqual(response.status_code, 200)
        question_keys = [item['question_key'] for item in response.json()]
        self.assertEqual(question_keys, ['shirt_size'])

    def test_list_rejects_invalid_form_type(self):
        response = self.client.get(
            '/applicationquestions/',
            {
                'event': str(self.active_event.id),
                'form_type': 'X',
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('form_type', response.json())


@keycloak_test
class ConfigurableQuestionKeyValidationTests(EventTestCase):
    """
    Question keys that match a built-in field on the create endpoint are
    removed from the payload before saving, so they must be rejected.
    """

    APPLICATION = models.ConfigurableQuestion.FormType.APPLICATION
    RSVP = models.ConfigurableQuestion.FormType.RSVP

    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def _post_question(self, question_key, form_type):
        return self.client.post(
            '/applicationquestions/',
            {
                'question_key': question_key,
                'question_text': 'Some question?',
                'question_type': models.ConfigurableQuestion.QuestionType.TEXT,
                'form_type': form_type,
            },
            format='json',
        )

    def _create_question(self, question_key, form_type):
        # ORM creation bypasses validation, like questions that predate it.
        return models.ConfigurableQuestion.objects.create(
            event=self.active_event,
            form_type=form_type,
            question_key=question_key,
            question_text='Some question?',
            question_type=models.ConfigurableQuestion.QuestionType.TEXT,
        )

    # RSVP flow

    def test_rsvp_rejects_event_rsvp_field_key(self):
        response = self._post_question('shirt_size', self.RSVP)

        self.assertEqual(response.status_code, 400)
        self.assertIn('question_key', response.json())

    def test_rsvp_rejects_attendee_field_key(self):
        response = self._post_question('email', self.RSVP)

        self.assertEqual(response.status_code, 400)
        self.assertIn('question_key', response.json())

    def test_rsvp_rejects_keys_read_directly_by_the_view(self):
        for key in ('sponsor_handler', 'guardian_of'):
            with self.subTest(key=key):
                response = self._post_question(key, self.RSVP)

                self.assertEqual(response.status_code, 400)
                self.assertIn('question_key', response.json())

    def test_rsvp_allows_migrated_legacy_keys(self):
        for key in (
            'loaner_headset_preference',
            'breakthrough_hacks_interest',
            'special_interest_track_one',
            'special_interest_track_two',
            'device_preference_ranked',
        ):
            with self.subTest(key=key):
                response = self._post_question(key, self.RSVP)

                self.assertEqual(response.status_code, 201)

    def test_rsvp_allows_new_key(self):
        response = self._post_question('favorite_color', self.RSVP)

        self.assertEqual(response.status_code, 201)

    # Application flow

    def test_application_rejects_application_field_key(self):
        for key in ('first_name', 'email', 'portfolio'):
            with self.subTest(key=key):
                response = self._post_question(key, self.APPLICATION)

                self.assertEqual(response.status_code, 400)
                self.assertIn('question_key', response.json())

    def test_application_allows_migrated_keys(self):
        for key in (
            'theme_essay',
            'theme_interest_track_one',
            'hardware_hack_interest',
            'hardware_hack_detail',
        ):
            with self.subTest(key=key):
                response = self._post_question(key, self.APPLICATION)

                self.assertEqual(response.status_code, 201)

    def test_application_allows_new_key(self):
        response = self._post_question('favorite_color', self.APPLICATION)

        self.assertEqual(response.status_code, 201)

    # Both flows

    def test_reserved_keys_are_scoped_to_the_form_type(self):
        # shirt_size is a built-in RSVP field but not an Application field.
        response = self._post_question('shirt_size', self.APPLICATION)

        self.assertEqual(response.status_code, 201)

    def test_editing_existing_question_with_reserved_key_is_allowed(self):
        for form_type, key in (
            (self.RSVP, 'shirt_size'),
            (self.APPLICATION, 'portfolio'),
        ):
            with self.subTest(form_type=form_type):
                question = self._create_question(key, form_type)

                response = self.client.patch(
                    f'/applicationquestions/{question.id}/',
                    {'question_text': 'Reworded?'},
                    format='json',
                )

                self.assertEqual(response.status_code, 200)

    def test_renaming_to_reserved_key_is_rejected(self):
        for form_type in (self.RSVP, self.APPLICATION):
            with self.subTest(form_type=form_type):
                question = self._create_question('favorite_color', form_type)

                response = self.client.patch(
                    f'/applicationquestions/{question.id}/',
                    {'question_key': 'email'},
                    format='json',
                )

                self.assertEqual(response.status_code, 400)
                self.assertIn('question_key', response.json())

    def test_changing_form_type_revalidates_the_key(self):
        # Valid as an application question, reserved once it's an RSVP one.
        question = self._create_question('shirt_size', self.APPLICATION)

        response = self.client.patch(
            f'/applicationquestions/{question.id}/',
            {'form_type': self.RSVP},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('question_key', response.json())


@keycloak_test
class SponsorEventEngagementTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        models.Event.objects.exclude(id=self.active_event.id).update(is_active=False)
        self.inactive_event = factories.EventFactory(is_active=False)
        self.sponsor = models.Sponsor.objects.create(name='Test Sponsor')

    def test_create_for_non_active_event_in_body(self):
        response = self.client.post(
            '/sponsoreventengagements/',
            {
                'sponsor': str(self.sponsor.id),
                'event': str(self.inactive_event.id),
                'tier': models.SponsorTier.TIER_1,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        engagement = models.SponsorEventEngagement.objects.get(id=response.json()['id'])
        self.assertEqual(engagement.event_id, self.inactive_event.id)
        self.assertEqual(engagement.sponsor_id, self.sponsor.id)

    def test_create_for_non_active_event_in_query_param(self):
        response = self.client.post(
            f'/sponsoreventengagements/?event={self.inactive_event.id}',
            {
                'sponsor': str(self.sponsor.id),
                'tier': models.SponsorTier.TIER_2,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        engagement = models.SponsorEventEngagement.objects.get(id=response.json()['id'])
        self.assertEqual(engagement.event_id, self.inactive_event.id)

    def test_create_without_event_defaults_to_active(self):
        response = self.client.post(
            '/sponsoreventengagements/',
            {
                'sponsor': str(self.sponsor.id),
                'tier': models.SponsorTier.TIER_3,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        engagement = models.SponsorEventEngagement.objects.get(id=response.json()['id'])
        self.assertEqual(engagement.event_id, self.active_event.id)

    def test_list_for_non_active_event(self):
        engagement = models.SponsorEventEngagement.objects.create(
            sponsor=self.sponsor,
            event=self.inactive_event,
            tier=models.SponsorTier.TIER_1,
        )

        response = self.client.get(
            '/sponsoreventengagements/',
            {'event': str(self.inactive_event.id)},
        )

        self.assertEqual(response.status_code, 200)
        ids = [item['id'] for item in response.json()]
        self.assertEqual(ids, [str(engagement.id)])

    def test_patch_engagement_on_non_active_event_without_event_param(self):
        engagement = models.SponsorEventEngagement.objects.create(
            sponsor=self.sponsor,
            event=self.inactive_event,
            tier=models.SponsorTier.TIER_1,
        )

        response = self.client.patch(
            f'/sponsoreventengagements/{engagement.id}/',
            {'tier': models.SponsorTier.TIER_4},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        engagement.refresh_from_db()
        self.assertEqual(engagement.tier, models.SponsorTier.TIER_4)
        self.assertEqual(engagement.event_id, self.inactive_event.id)



class EventDatesTests(TestCase):
    TZ = 'America/New_York'

    def test_format_event_date_uses_event_timezone(self):
        # 03:00 UTC on Jan 22 is still Jan 21 in Boston.
        dt = datetime(2026, 1, 22, 3, 0, tzinfo=timezone.utc)
        self.assertEqual(event_dates.format_event_date(dt, self.TZ), 'January 21, 2026')
        self.assertEqual(event_dates.format_event_month(dt, self.TZ), 'January')

    def test_validate_iana_timezone(self):
        event_dates.validate_iana_timezone(self.TZ)
        with self.assertRaises(ValidationError):
            event_dates.validate_iana_timezone('Mars/Olympus_Mons')

    def test_default_mentor_window_keeps_wall_clock_across_dst(self):
        # DST starts Mar 8, 2026: event ends 5pm EDT, mentors leave 5pm EST the day before.
        start = datetime(2026, 3, 6, 14, 0, tzinfo=timezone.utc)  # 9am EST
        end = datetime(2026, 3, 8, 21, 0, tzinfo=timezone.utc)  # 5pm EDT
        mentor_start, mentor_end = event_dates.default_mentor_window(start, end, self.TZ)
        self.assertEqual(mentor_start, start)
        self.assertEqual(mentor_end, datetime(2026, 3, 7, 22, 0, tzinfo=timezone.utc))

    def test_default_judging_window_is_last_day(self):
        start = datetime(2026, 3, 6, 14, 0, tzinfo=timezone.utc)  # 9am EST
        end = datetime(2026, 3, 8, 21, 0, tzinfo=timezone.utc)  # 5pm EDT
        judging_start, judging_end = event_dates.default_judging_window(start, end, self.TZ)
        self.assertEqual(judging_start, datetime(2026, 3, 8, 13, 0, tzinfo=timezone.utc))  # 9am EDT
        self.assertEqual(judging_end, end)

    def test_default_judging_window_falls_back_to_midnight(self):
        start = datetime(2026, 1, 22, 23, 0, tzinfo=timezone.utc)  # 6pm EST
        end = datetime(2026, 1, 26, 22, 0, tzinfo=timezone.utc)  # 5pm EST
        judging_start, _ = event_dates.default_judging_window(start, end, self.TZ)
        self.assertEqual(judging_start, datetime(2026, 1, 26, 5, 0, tzinfo=timezone.utc))


@keycloak_test
class EventApiTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.event = self.active_event
        self.event.start_date = datetime(2026, 1, 22, 13, 0, tzinfo=timezone.utc)
        self.event.end_date = datetime(2026, 1, 26, 22, 0, tzinfo=timezone.utc)
        self.event.save()

    def test_create_requires_timezone(self):
        response = self.client.post('/events/', {
            'name': 'No TZ',
            'start_date': '2026-01-22T13:00:00Z',
            'end_date': '2026-01-26T22:00:00Z',
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('timezone', response.json())

    def test_rejects_invalid_timezone(self):
        response = self.client.patch(
            f'/events/{self.event.id}/', {'timezone': 'Mars/Olympus_Mons'}, format='json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('timezone', response.json())

    def test_rejects_end_before_start_using_existing_values(self):
        response = self.client.patch(
            f'/events/{self.event.id}/', {'end_date': '2026-01-21T00:00:00Z'}, format='json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('end_date', response.json())

    def test_rejects_judging_end_before_start(self):
        response = self.client.patch(f'/events/{self.event.id}/', {
            'judging_start_date': '2026-01-26T17:00:00Z',
            'judging_end_date': '2026-01-26T16:00:00Z',
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('judging_end_date', response.json())

    def test_phase_windows_may_fall_outside_event(self):
        response = self.client.patch(f'/events/{self.event.id}/', {
            'mentor_start_date': '2026-01-21T13:00:00Z',
            'mentor_end_date': '2026-01-25T22:00:00Z',
            'judging_start_date': '2026-01-26T17:00:00Z',
            'judging_end_date': '2026-01-26T23:00:00Z',
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.event.refresh_from_db()
        self.assertEqual(
            self.event.mentor_start_date, datetime(2026, 1, 21, 13, 0, tzinfo=timezone.utc)
        )

    def test_active_event_exposes_schedule_fields(self):
        self.event.discord_url = 'https://discord.gg/example'
        self.event.save()
        response = self.client.get('/events/get-active/')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['timezone'], 'America/New_York')
        self.assertEqual(data['discord_url'], 'https://discord.gg/example')
        for field in ('mentor_start_date', 'mentor_end_date', 'judging_start_date',
                      'judging_end_date', 'rsvp_deadline', 'special_tracks_url',
                      'parent_consent_form_url', 'discounts_page_url',
                      'visa_support_form_url', 'allow_under_18'):
            self.assertIn(field, data)


class AllowUnder18Tests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        factories.GroupFactory()
        self.application = factories.ApplicationFactory(
            resume=factories.UploadedFileFactory(),
            participation_class=models.ParticipationClass.PARTICIPANT,
        )
        patcher = patch('infrastructure.views.handle_keycloak_account_creation')
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_allowed(self, allowed):
        self.active_event.allow_under_18 = allowed
        self.active_event.save()

    def apply(self, age_group):
        data = dict(serializers.ApplicationSerializer(self.application).data)
        del data['id']
        data['resume'] = factories.UploadedFileFactory().id
        data['age_group'] = age_group
        models.Application.objects.for_event(self.active_event).delete()
        return self.client.post('/applications/', data, format='json')

    def rsvp(self, **data):
        return self.client.post('/rsvps/', {
            'application': str(self.application.id),
            'dietary_restrictions': [],
            'dietary_allergies': [],
            'us_visa_support_is_required': False,
            'agree_to_media_release': True,
            'agree_to_rules_code_of_conduct': True,
            'emergency_contact_name': 'Grace Hopper',
            'personal_phone_number': '+14072394137',
            'emergency_contact_phone_number': '+14072394137',
            'emergency_contact_email': 'grace@example.com',
            'emergency_contact_relationship': 'Friend',
            **data,
        }, format='json')

    def get_rsvps(self):
        return models.EventRsvp.objects.for_event(self.active_event)

    def test_minor_can_apply_when_allowed(self):
        self.assertEqual(self.apply('A').status_code, 201)

    def test_minor_cannot_apply_when_not_allowed(self):
        self.set_allowed(False)
        response = self.apply('A')
        self.assertEqual(response.status_code, 400)
        self.assertIn('age_group', response.json())

    def test_other_age_groups_can_apply_when_not_allowed(self):
        self.set_allowed(False)
        for age_group in ('B', 'H'):
            with self.subTest(age_group=age_group):
                self.assertEqual(self.apply(age_group).status_code, 201)

    def test_existing_minor_application_stays_editable(self):
        self.application.age_group = 'A'
        self.application.save()
        self.set_allowed(False)
        response = self.client.patch(
            f'/applications/{self.application.id}/',
            {'age_group': 'A', 'last_name': 'Edited'}, format='json',
        )
        self.assertEqual(response.status_code, 200)

    def test_minor_rsvp_saves_parental_consent_when_allowed(self):
        response = self.rsvp(under_18_by_date=True, parental_consent_form_signed=True)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(self.get_rsvps().get().parental_consent_form_signed)

    def test_hacker_rsvp_requires_age_confirmation_when_not_allowed(self):
        self.set_allowed(False)
        attendee_count = models.Attendee.objects.count()
        for data in ({}, {'under_18_by_date': None}, {'under_18_by_date': True}):
            with self.subTest(data=data):
                response = self.rsvp(**data)
                self.assertEqual(response.status_code, 400)
                self.assertIn('under_18_by_date', response.json())
        self.assertFalse(self.get_rsvps().exists())
        self.assertEqual(models.Attendee.objects.count(), attendee_count)

        self.assertEqual(self.rsvp(under_18_by_date=False).status_code, 201)

    def test_mentor_rsvp_needs_no_age_confirmation(self):
        self.set_allowed(False)
        self.application.participation_class = models.ParticipationClass.MENTOR
        self.application.save()
        self.assertEqual(self.rsvp(under_18_by_date=None).status_code, 201)


class EventEmailTemplateTests(TestCase):
    def setUp(self):
        self.event = factories.EventFactory(
            name='Reality Hack at MIT 2027',
            start_date=datetime(2027, 1, 21, 13, 0, tzinfo=timezone.utc),  # 8am EST
            end_date=datetime(2027, 1, 25, 22, 0, tzinfo=timezone.utc),  # 5pm EST
        )

    @patch.dict(os.environ, {'FRONTEND_DOMAIN': 'http://localhost:3000'})
    def test_hacker_rsvp_request_uses_event_fields(self):
        self.event.discord_url = 'https://discord.gg/example'
        self.event.special_tracks_url = 'https://example.com/tracks'
        # 03:00 UTC Jan 11 is Jan 10 in Boston.
        self.event.rsvp_deadline = datetime(2027, 1, 11, 3, 0, tzinfo=timezone.utc)
        subject, body = email.get_hacker_rsvp_request_template('Ada', 'abc', self.event)
        self.assertEqual(subject, 'RSVP to Reality Hack at MIT 2027 and Secure Your Spot')
        self.assertIn('hacker at Reality Hack at MIT 2027', body)
        self.assertIn('welcoming you in January', body)
        self.assertIn('https://discord.gg/example', body)
        self.assertIn('https://example.com/tracks', body)
        self.assertIn('Please submit your RSVP by January 10, 2027', body)
        self.assertNotIn('2026', body)

    @patch.dict(os.environ, {'FRONTEND_DOMAIN': 'http://localhost:3000'})
    def test_hacker_rsvp_request_omits_unset_fields(self):
        _, body = email.get_hacker_rsvp_request_template('Ada', 'abc', self.event)
        self.assertNotIn('join our Discord here', body)
        self.assertNotIn('special tracks', body)
        self.assertNotIn('Please submit your RSVP by', body)

    @patch.dict(os.environ, {'FRONTEND_DOMAIN': 'http://localhost:3000'})
    def test_hacker_rsvp_request_mentions_minors_only_when_allowed(self):
        _, body = email.get_hacker_rsvp_request_template('Ada', 'abc', self.event)
        self.assertIn('17 and under', body)

        self.event.allow_under_18 = False
        _, body = email.get_hacker_rsvp_request_template('Ada', 'abc', self.event)
        self.assertNotIn('17 and under', body)
        self.assertNotIn('guardian', body)

    @patch.dict(os.environ, {'FRONTEND_DOMAIN': 'http://localhost:3000'})
    def test_judge_rsvp_request_defaults_to_last_day(self):
        _, body = email.get_judge_rsvp_request_template('Ada', 'abc', self.event)
        self.assertIn('judging day, January 25, 2027', body)

        self.event.judging_start_date = datetime(2027, 1, 24, 17, 0, tzinfo=timezone.utc)
        _, body = email.get_judge_rsvp_request_template('Ada', 'abc', self.event)
        self.assertIn('judging day, January 24, 2027', body)

    def test_application_confirmation_uses_event_name(self):
        subject, body = email.get_mentor_application_confirmation_template('Ada', self.event)
        self.assertEqual(subject, 'Mentor Interest Confirmation for Reality Hack at MIT 2027')
        self.assertIn('Mentor Interest Form for Reality Hack at MIT 2027', body)


class EventScheduleBackfillTests(TestCase):
    def setUp(self):
        self.migration = importlib.import_module(
            'infrastructure.migrations.0066_event_timezone_and_schedule'
        )

    def test_backfills_phase_windows_and_2026_values(self):
        event = factories.EventFactory(
            name='Reality Hack at MIT 2026',
            start_date=datetime(2026, 1, 22, 13, 0, tzinfo=timezone.utc),  # 8am EST
            end_date=datetime(2026, 1, 26, 22, 0, tzinfo=timezone.utc),  # 5pm EST
        )
        self.migration.backfill_event_schedule(django_apps, None)
        event.refresh_from_db()

        self.assertEqual(event.mentor_start_date, event.start_date)
        self.assertEqual(event.mentor_end_date, datetime(2026, 1, 25, 22, 0, tzinfo=timezone.utc))
        self.assertEqual(event.judging_start_date, datetime(2026, 1, 26, 13, 0, tzinfo=timezone.utc))
        self.assertEqual(event.judging_end_date, event.end_date)
        self.assertEqual(event.discord_url, 'https://discord.gg/XfDXqwTPfv')
        self.assertEqual(
            event_dates.format_event_date(event.rsvp_deadline, event.timezone), 'January 11, 2026'
        )

    def test_backfill_preserves_existing_values(self):
        judging_start = datetime(2026, 1, 26, 17, 0, tzinfo=timezone.utc)
        event = factories.EventFactory(judging_start_date=judging_start)
        self.migration.backfill_event_schedule(django_apps, None)
        event.refresh_from_db()
        self.assertEqual(event.judging_start_date, judging_start)
        self.assertIsNone(event.discord_url)
