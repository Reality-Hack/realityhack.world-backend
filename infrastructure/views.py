from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.db.models import F, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page, never_cache
from django.views.decorators.vary import vary_on_headers
from django_keycloak_auth.decorators import keycloak_roles
from django_filters import rest_framework as filters
from rest_framework import permissions, serializers as drf_serializers, status, viewsets
from rest_framework.decorators import api_view
from rest_framework.pagination import PageNumberPagination
from rest_framework.views import APIView
from rest_framework.response import Response
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiTypes
from infrastructure.keycloak import KeycloakRoles
from infrastructure.mixins import LoggingMixin, EventScopedLoggingViewSet
from infrastructure.event_context import get_active_event
from infrastructure.services.email_queue import send_rsvp_email
from infrastructure.services import application_stats
from infrastructure.services import gavel_sync
from infrastructure.services import team_directory
from infrastructure.serializers import (ConnectionCreateSerializer,
                                        ConnectionSerializer,
                                        ConnectionUpdateSerializer,
                                        DirectoryCardSerializer,
                                        TeamFormationProfileSerializer)
from infrastructure.models import (Application,
                                   Attendee, AttendeePreference,
                                   DestinyTeam, DestinyTeamAttendeeVibe,
                                   EventDestinyHardware, EventTrack,
                                   Hardware, HardwareDevice, HardwareRequest,
                                   LightHouse, Location, MentorHelpRequest,
                                   Project, Skill,
                                   SkillProficiency, Table, Team, UploadedFile,
                                   Workshop, SponsorEventEngagement,
                                   WorkshopAttendee, EventRsvp, Sponsor, Event,
                                   ConfigurableQuestion, ConfigurableQuestionChoice,
                                   ApplicationQuestionResponse, GavelSyncLog,
                                   ParticipationClass, ParticipationRole)
from infrastructure.serializers import (ApplicationSerializer,
                                        ApplicationWeeklyStatsSerializer,
                                        GavelClearResultSerializer,
                                        GavelErrorSerializer,
                                        GavelSyncLogSerializer,
                                        GavelSyncRequestSerializer,
                                        GavelSyncResultSerializer,
                                        GavelInviteRequestSerializer,
                                        GavelEventStateRequestSerializer,
                                        GavelEventSummarySerializer,
                                        GavelInviteResultSerializer,
                                        GavelSyncStatusSerializer,
                                        ApplicationDetailSerializer,
                                        ApplicationQuestionSerializer,
                                        ApplicationQuestionChoiceSerializer,
                                        AttendeeDetailSerializer,
                                        AttendeeListSerializer,
                                        AttendeePatchSerializer,
                                        AttendeePreferenceSerializer,
                                        AttendeeRSVPCreateSerializer,
                                        AttendeeRSVPSerializer,
                                        AttendeeSerializer,
                                        DestinyTeamAttendeeVibeSerializer,
                                        DestinyTeamSerializer,
                                        DestinyTeamUpdateSerializer,
                                        DiscordUsernameRoleSerializer,
                                        FileUploadSerializer,
                                        GroupDetailSerializer,
                                        HardwareCountDetailSerializer,
                                        HardwareCountSerializer,
                                        HardwareCreateSerializer,
                                        HardwareDeviceDetailSerializer,
                                        HardwareDeviceHistorySerializer,
                                        HardwareDeviceSerializer,
                                        HardwareRequestCreateSerializer,
                                        HardwareRequestDetailSerializer,
                                        HardwareRequestListSerializer,
                                        HardwareRequestSerializer,
                                        HardwareSerializer,
                                        LightHouseSerializer, EventRsvpDetailSerializer,
                                        LocationSerializer, EventRsvpSerializer,
                                        MentorHelpRequestHistorySerializer,
                                        MentorHelpRequestReadSerializer,
                                        MentorHelpRequestSerializer,
                                        ProjectSerializer,
                                        SkillProficiencyCreateSerializer,
                                        SkillProficiencyDetailSerializer,
                                        SkillProficiencySerializer,
                                        SkillSerializer, TableCreateSerializer,
                                        TableDetailSerializer, TableSerializer,
                                        TeamCreateSerializer, TeamUpdateSerializer,
                                        TeamDetailSerializer, TeamSerializer,
                                        WorkshopAttendeeSerializer,
                                        WorkshopSerializer, EventSerializer,
                                        EventTrackSerializer, SponsorSerializer,
                                        EventDestinyHardwareSerializer,
                                        EventRsvpAttendeeOptionSerializer,
                                        PublicEventSerializer,
                                        SponsorEventEngagementSerializer,
                                        QueueRsvpEmailsSerializer)
from infrastructure.filters import (
    ApplicationFilterSet,
    TeamFilter,
    MentorHelpRequestFilter,
    ProjectFilter,
    HardwareDeviceFilter,
    HardwareDeviceHistoryFilter,
    HardwareRequestFilter,
    WorkshopFilter,
    WorkshopAttendeeFilter,
)
from infrastructure.utils.question_responses import (
    extract_dynamic_responses,
    save_question_responses,
)
from infrastructure.utils.rsvp_helpers import (
    get_sponsor_handler,
    get_guardian_of,
    get_application,
    create_event_rsvp_from_request,
    get_or_create_attendee_from_request,
    handle_keycloak_account_creation,
)

# Friendly messages for DB constraint violations, keyed by constraint name
APPLICATION_INTEGRITY_ERROR_MESSAGES = {
    "unique_accepted_in_person_per_email_event": (
        "Another application with this email is already accepted for this event."
    ),
}


def attendee_from_userinfo(request):  # pragma: nocover
    authentication_id = request.userinfo.get("sub")
    try:
        return Attendee.objects.get(authentication_id=authentication_id)
    except Attendee.DoesNotExist:
        raise Http404(
            f"No attendee matches the authentication_id: \"{authentication_id}\""
        )


def check_user(
    request,
    pk,
    special_roles={KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER}
):
    if any(special_role in request.roles for special_role in special_roles):
        return "admin"
    if str(attendee_from_userinfo(request).id) != str(pk):
        raise PermissionDenied("You cannot modify people other than yourself.")
    return "user"


def prepare_attendee_for_detail(attendee, event=None):
    if event is None:
        event = get_active_event()
    # limit queries to speed up endpoint response time
    attendee.skill_proficiencies = []
    # SkillProficiency.objects.for_event(event).filter(attendee=attendee)
    attendee.team = Team.objects.for_event(event).filter(
        attendees=attendee
    ).first()
    attendee.event_rsvp = EventRsvp.objects.for_event(event).filter(
        attendee=attendee
    ).first()
    attendee.hardware_devices = []
    # HardwareDevice.objects.for_event(event).filter(checked_out_to=attendee.id)
    attendee.workshops = []
    # WorkshopAttendee.objects.for_event(event).filter(attendee=attendee.id)
    # Properly scope event-scoped ManyToMany fields to avoid EventScopingError
    # Store in separate attributes since direct ManyToMany assignment is prohibited
    attendee._cached_intended_event_tracks = list(
        attendee.intended_event_tracks.all_events().filter(event=event)
    )
    attendee._cached_prefers_event_destiny_hardware = list(
        attendee.prefers_event_destiny_hardware.all_events().filter(event=event)
    )
    return attendee


@cache_page(60 * 3)
@vary_on_headers("Authorization")
@keycloak_roles([
    KeycloakRoles.ORGANIZER,
    KeycloakRoles.ADMIN,
    KeycloakRoles.ATTENDEE,
    KeycloakRoles.MENTOR,
    KeycloakRoles.JUDGE,
    KeycloakRoles.VOLUNTEER,
    KeycloakRoles.SPONSOR,
    KeycloakRoles.GUARDIAN,
    KeycloakRoles.MEDIA,
])
@extend_schema(
    methods=['GET'],
    request=None,
    responses={200: AttendeeDetailSerializer},
    description="Get detailed information about an authenticated user."
)
@extend_schema(
    methods=['PATCH'],
    request=AttendeePatchSerializer,
    responses={200: AttendeePatchSerializer},
    description="Update the authenticated user's information."
)
@api_view(['GET', 'PATCH'])
def me(request):
    """
    API endpoint for getting detailed information about an authenticated user.
    """
    if request.method == "GET":
        event = get_active_event()
        attendee = attendee_from_userinfo(request)
        attendee.skill_proficiencies = SkillProficiency.objects.for_event(event).filter(
            attendee=attendee)
        attendee = prepare_attendee_for_detail(attendee, event)
        serializer = AttendeeDetailSerializer(attendee)
        return Response(serializer.data)
    else:  # PATCH
        attendee = attendee_from_userinfo(request)
        serializer = AttendeePatchSerializer(data=request.data, partial=True)
        if serializer.is_valid():
            for key in request.data.keys():
                if key == "profile_image":
                    try:
                        uploaded_file = UploadedFile.objects.get(id=request.data["profile_image"])
                        attendee.profile_image = uploaded_file
                    except UploadedFile.DoesNotExist:  # pragma: nocover
                        raise Http404(f"No uploaded file matches the id: \"{request.data['profile_image']}\"")
                else:
                    setattr(attendee, key, request.data[key])
            attendee.save()
            serializer = AttendeePatchSerializer(attendee)
            return Response(serializer.data, status=200)
        else:
            return Response(serializer.errors,
                            status=status.HTTP_400_BAD_REQUEST)


class AttendeeViewSet(LoggingMixin, viewsets.ModelViewSet):
    """
    API endpoint that allows users to be viewed or edited.
    """
    queryset = Attendee.objects.all().order_by('-date_joined')
    permission_classes = [permissions.AllowAny]
    filterset_fields = [
        'first_name', 'last_name', 'communications_platform_username', 'email',
        'participation_class', 'participation_role', 'checked_in_at'
    ]
    keycloak_roles = {
        'GET': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN, KeycloakRoles.ATTENDEE],
        'DELETE': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'PATCH': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN, KeycloakRoles.ATTENDEE]
    }

    def get_serializer_class(self):
        if self.action == 'partial_update':
            return AttendeePatchSerializer
        elif self.action == "list":
            return AttendeeListSerializer
        return AttendeeSerializer

    def retrieve(self, request, pk=None):
        check_user(request, pk)
        attendee = get_object_or_404(Attendee, pk=pk)
        attendee = prepare_attendee_for_detail(attendee)
        serializer = AttendeeDetailSerializer(attendee)
        return Response(serializer.data)

    def update(self, request, pk=None, **kwargs):
        check_user(request, pk)
        response = super().update(request, pk=pk, **kwargs)
        self._invalidate_list_cache(request)
        return response

    def partial_update(self, request, pk=None, **kwargs):
        check_user(request, pk)
        response = super().partial_update(request, pk, **kwargs)
        self._invalidate_list_cache(request)
        return response

    @method_decorator(never_cache)
    # @method_decorator(cache_page(60 * 60 * 2))
    def list(self, request):
        return super().list(request)

    def _invalidate_list_cache(self, request):
        """Invalidate the cache for the attendees list endpoint."""
        cache.clear()


class AttendeeRSVPViewSet(LoggingMixin, viewsets.ModelViewSet):
    """
    API endpoint that allows users to be viewed or edited.
    """
    queryset = Attendee.objects.all().order_by('-date_joined')
    serializer_class = AttendeeRSVPSerializer
    permission_classes = [permissions.AllowAny]
    filterset_fields = [
        'first_name', 'last_name', 'communications_platform_username', 'email',
        'checked_in_at', 'participation_class', 'participation_role'
    ]
    keycloak_roles = {
        'GET': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'DELETE': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'PATCH': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
    }

    def get_serializer_class(self):
        if self.action == 'create':  # pragma: nocover
            return AttendeeRSVPCreateSerializer
        return AttendeeRSVPSerializer

    def create(self, request):
        event = get_active_event()
        if not event:
            return Response(
                {"error": "No active event found"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Pull configurable question answers out of the payload before any
        # serializer sees them so they're only stored as RsvpQuestionResponse
        # rows, not in the legacy Attendee/EventRsvp columns.
        dynamic_responses = extract_dynamic_responses(
            request.data,
            event,
            ConfigurableQuestion.FormType.RSVP,
        )

        application = None
        sponsor_handler = get_sponsor_handler(request.data.get("sponsor_handler"))
        guardian_of = get_guardian_of(request.data.get("guardian_of"))

        if application_id := request.data.get("application"):
            application = get_application(application_id)
            if not application:
                return Response(
                    f"No application ID matches the query: \"{application_id}\"",
                    status=status.HTTP_400_BAD_REQUEST
                )

        try:
            attendee = get_or_create_attendee_from_request(request, application)
        except ValidationError as e:
            return Response(
                e.message_dict,
                status=status.HTTP_400_BAD_REQUEST
            )
        except ValueError as e:
            return Response(
                str(e),
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            event_rsvp = create_event_rsvp_from_request(
                request, attendee, application, dynamic_responses
            )
        except ValidationError as e:
            return Response(
                e.message_dict,
                status=status.HTTP_400_BAD_REQUEST
            )

        attendee.sponsor_handler = sponsor_handler
        attendee.save()
        if guardian_of:
            attendee.guardian_of.set(
                [guardian_of_attendee.id for guardian_of_attendee in guardian_of]
            )

        handle_keycloak_account_creation(attendee, event_rsvp.participation_class)
        serializer = AttendeeRSVPSerializer(attendee)
        return Response(serializer.data, status=201)


class SkillViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows skills to be viewed or edited.
    """
    queryset = Skill.objects.all()
    serializer_class = SkillSerializer
    permission_classes = [permissions.AllowAny]


class LocationViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows locations to be viewed or edited.
    """
    queryset = Location.objects.all()
    serializer_class = LocationSerializer
    permission_classes = [permissions.AllowAny]


class TableViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows tables to be viewed or edited.
    """
    queryset = Table.objects.all()
    permission_classes = [permissions.AllowAny]

    def get_serializer_class(self):
        if self.action == 'list':
            return TableSerializer
        if self.action == 'create':
            return TableCreateSerializer
        return TableSerializer

    def retrieve(self, request, pk=None):
        event = self.get_event()
        table = get_object_or_404(Table.objects.for_event(event), pk=pk)
        try:
            table.team = Team.objects.for_event(event).get(table=table)
        except Team.DoesNotExist:  # pragma: nocover
            table.team = None
        try:
            table.lighthouse = LightHouse.objects.for_event(event).get(table=table)
        except LightHouse.DoesNotExist:
            table.lighthouse = None
        serializer = TableDetailSerializer(table)
        return Response(serializer.data)

    def list(self, request):
        event = self.get_event()
        queryset = Table.objects.for_event(event).all()
        serializer = TableSerializer(queryset, many=True)
        return Response(serializer.data)


class TeamViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows teams to be viewed or edited.
    """
    queryset = Team.objects.all()
    permission_classes = [permissions.AllowAny]
    filterset_class = TeamFilter

    def get_serializer_class(self):
        if self.action == 'list':
            return TeamSerializer
        if self.action == 'create':
            return TeamCreateSerializer
        if self.action == 'partial_update':
            return TeamUpdateSerializer
        if self.action == 'retrieve':
            return TeamDetailSerializer
        return TeamSerializer

    TABLE_REQUIRED_ERROR = {"table": "A table is required to register a team for this event."}

    @staticmethod
    def _has_table(value):
        """True when a table payload (a PK, or a {'id': ...} dict) names a table."""
        if isinstance(value, dict):
            return bool(value.get('id'))
        return bool(value)

    @staticmethod
    def _is_community_hack(data):
        """True when the request marks the team as Community Hack (accepts JSON or form values)."""
        try:
            return drf_serializers.BooleanField().to_internal_value(data.get('community_hack', False))
        except drf_serializers.ValidationError:
            return False

    def create(self, request, *args, **kwargs):
        event = self.get_event()
        # Community Hack teams never need a table.
        if (event and event.require_table_for_registration
                and not self._is_community_hack(request.data)
                and not self._has_table(request.data.get('table'))):
            return Response(self.TABLE_REQUIRED_ERROR, status=status.HTTP_400_BAD_REQUEST)
        return super().create(request, *args, **kwargs)

    def retrieve(self, request, pk=None):
        event = self.get_event()
        team = get_object_or_404(Team.objects.for_event(event), pk=pk)
        try:
            team.project = Project.objects.for_event(event).get(team=team)
        except Project.DoesNotExist:
            team.project = None
        try:
            team.lighthouse = LightHouse.objects.for_event(event).get(table=team.table)
        except (Table.DoesNotExist, LightHouse.DoesNotExist):
            team.lighthouse = None
        serializer = TeamDetailSerializer(team)
        return Response(serializer.data)

    def partial_update(self, request, *args, **kwargs):
        team = self.get_object()
        event = self.get_event()

        project_fields = request.data.get('project')
        if project_fields:
            request.data.pop('project', None)
            try:
                team.project = Project.objects.for_event(event).get(team=team)
            except Project.DoesNotExist:
                team.project = Project(**project_fields, event=event)
            serialized_project = ProjectSerializer(team.project, project_fields, partial=True)
            if serialized_project.is_valid():
                serialized_project.update(team.project, serialized_project.validated_data)
            else:
                return Response(serialized_project.errors, status=status.HTTP_400_BAD_REQUEST)
            team.project.save()

        table_fields = request.data.get('table')
        if table_fields:
            request.data.pop('table', None)
            try:
                table = Table.objects.for_event(event).get(id=table_fields.get('id'))
                team.table = table
                team.save()
            except Table.DoesNotExist:
                return Response(
                    {"table": f"Table with id {table_fields.get('id')} does not exist"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            except (AttributeError, ValidationError):
                # AttributeError: payload isn't a dict; ValidationError: id isn't a valid UUID.
                return Response(
                    {"table": "Invalid table data format. Expected {'id': <table_id>}"},
                    status=status.HTTP_400_BAD_REQUEST
                )
        return super().partial_update(request, *args, **kwargs)


class LightHouseViewSet(LoggingMixin, viewsets.ViewSet):
    """
    API endpoint that allows Reality Kits to be viewed or edited.
    """
    permission_classes = [permissions.AllowAny]
    lookup_field = "table__number"
    keycloak_roles = {
        'GET': [KeycloakRoles.ATTENDEE],
        'POST': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'DELETE': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'PUT': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'PATCH': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN]
    }

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return LightHouseSerializer
        return LightHouseSerializer

    def list(self, request):
        event = get_active_event()
        queryset = LightHouse.objects.for_event(event).all()
        lighthouses = []
        for lighthouse in queryset:
            lighthouses.append(
                {
                    "id": lighthouse.id,
                    "table": lighthouse.table.number,
                    "ip_address": lighthouse.ip_address,
                    "mentor_requested": lighthouse.mentor_requested,
                    "announcement_pending": lighthouse.announcement_pending
                }
            )
        serializer = LightHouseSerializer(lighthouses, many=True)
        return Response(serializer.data)

    def create(self, request):
        event = get_active_event()
        lighthouse_message = request.data
        lighthouse_message._mutable = True
        lighthouse_query = LightHouse.objects.for_event(event).filter(
            table__number=lighthouse_message["table"])
        if len(lighthouse_query) > 0:
            lighthouse = lighthouse_query[0]
            lighthouse.ip_address = lighthouse_message["ip_address"]
            lighthouse.save()
        else:
            lighthouse = LightHouse.objects.create(
                event=event,
                table=Table.objects.for_event(event).get(number=lighthouse_message["table"]),
                ip_address=lighthouse_message["ip_address"]
            )
        lighthouse_message["mentor_requested"] = lighthouse.mentor_requested
        lighthouse_message["announcement_pending"] = lighthouse.announcement_pending
        return Response(data=lighthouse_message, status=201)


class MentorHelpRequestViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows mentor help requests to be viewed or edited.
    """
    queryset = MentorHelpRequest.objects.all().order_by('created_at')
    permission_classes = [permissions.AllowAny]
    filterset_class = MentorHelpRequestFilter
    serializer_class = MentorHelpRequestSerializer
    read_serializer_class = MentorHelpRequestReadSerializer
    keycloak_roles = {
        'GET': [KeycloakRoles.ATTENDEE, KeycloakRoles.MENTOR, KeycloakRoles.ADMIN,],
        'POST': [KeycloakRoles.ATTENDEE],
        'DELETE': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN, KeycloakRoles.ATTENDEE],
        'PATCH': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN, KeycloakRoles.MENTOR, KeycloakRoles.ATTENDEE]
    }

    def get_serializer_class(self):
        if self.action == 'list':
            return self.read_serializer_class
        return self.serializer_class


class MentorHelpRequestViewSetHistoryViewSet(LoggingMixin, viewsets.ModelViewSet):
    """
    API endpoint that allows mentor help requests historical records to be viewed.
    """
    queryset = MentorHelpRequest.history.model.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = MentorHelpRequestHistorySerializer
    filterset_fields = [
        'id', 'reporter', 'mentor', 'team', 'status'
    ]
    keycloak_roles = {
        'GET': [KeycloakRoles.ATTENDEE, KeycloakRoles.MENTOR],
        'POST': [KeycloakRoles.ADMIN],
        'DELETE': [KeycloakRoles.ADMIN],
        'PATCH': [KeycloakRoles.ADMIN]
    }

    def get_queryset(self):
        event = get_active_event()
        if not event:
            return self.queryset.none()
        return self.queryset.filter(event_id=event.id)


class DiscordViewSet(LoggingMixin, viewsets.ViewSet):
    """
    API Endpoint that allows for Discord information to be viewed or edited.
    """
    permission_classes = [permissions.AllowAny]
    lookup_field = "attendee__communications_platform_username"

    def get_serializer_class(self):
        if self.action == 'list':
            return DiscordUsernameRoleSerializer
        return DiscordUsernameRoleSerializer

    def list(self, request):
        queryset = Attendee.objects.all()
        serializer = DiscordUsernameRoleSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name='attendee__communications_platform_username',
                description='Discord username of the attendee',
                required=True,
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
            )
        ]
    )
    def destroy(self, request, attendee__communications_platform_username=None):
        event = get_active_event()
        attendee = get_object_or_404(Attendee, communications_platform_username=attendee__communications_platform_username)
        team = get_object_or_404(Team.objects.for_event(event), attendees__id=attendee.id)
        table = team.table
        lighthouse = get_object_or_404(LightHouse.objects.for_event(event), table=table.id)
        lighthouse.announcement_pending = LightHouse.AnnouncementStatus.RESOLVE
        lighthouse.save()
        serializer = LightHouseSerializer({
            "id": lighthouse.id,
            "table": lighthouse.table.number,
            "ip_address": lighthouse.ip_address,
            "mentor_requested": lighthouse.mentor_requested,
            "announcement_pending": lighthouse.announcement_pending
        })
        return Response(serializer.data)


class SkillProficiencyViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows skill proficiencies to be viewed or edited.
    """
    queryset = SkillProficiency.objects.all()
    permission_classes = [permissions.AllowAny]

    def get_serializer_class(self):
        if self.action == 'create':
            return SkillProficiencyCreateSerializer
        if self.action == 'partial_update':
            return SkillProficiencyCreateSerializer
        if self.action == 'retrieve':
            return SkillProficiencyDetailSerializer
        return SkillProficiencySerializer


class ProjectViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows projects to be viewed or edited.
    """
    queryset = Project.objects.all()
    serializer_class = ProjectSerializer
    permission_classes = [permissions.AllowAny]
    filterset_class = ProjectFilter


class GroupViewSet(LoggingMixin, viewsets.ModelViewSet):
    """
    API endpoint that allows groups to be viewed or edited.
    """
    queryset = Group.objects.all()
    serializer_class = GroupDetailSerializer
    permission_classes = [permissions.AllowAny]


def hardware_count(hardware_type, event):
    hardware_devices = HardwareDevice.objects.for_event(event).filter(
        hardware=hardware_type)
    hardware_requests = HardwareRequest.objects.for_event(event).filter(
        hardware=hardware_type)
    hardware_devices_total = hardware_devices.count()
    requests_checked_out = hardware_requests.filter(status="C").count()
    requests_approved = hardware_requests.filter(status="A").count()
    # not necessarily true with one of the ways this could work
    # assert requests_checked_out == hardware_devices.filter(checked_out_to__isnull=False).count()
    hardware_devices_taken = requests_approved + requests_checked_out
    hardware_devices_available = (
        hardware_devices_total - hardware_devices_taken
    )
    return hardware_devices_available, requests_checked_out, hardware_devices_total


class HardwareViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows hardware types to be viewed or edited.
    """
    queryset = Hardware.objects.all()
    serializer_class = HardwareSerializer
    permission_classes = [permissions.AllowAny]
    filterset_fields = ['relates_to_destiny_hardware', 'tags']
    keycloak_roles = {
        'OPTIONS': [KeycloakRoles.ATTENDEE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.SPONSOR, KeycloakRoles.VOLUNTEER, KeycloakRoles.MENTOR, KeycloakRoles.JUDGE],
        # organizers need GET to view hardware in requests
        'GET': [KeycloakRoles.ATTENDEE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.SPONSOR, KeycloakRoles.VOLUNTEER],
        'POST': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER, KeycloakRoles.SPONSOR, KeycloakRoles.VOLUNTEER],
        'DELETE': [KeycloakRoles.ADMIN, KeycloakRoles.SPONSOR],
        'PATCH': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER, KeycloakRoles.SPONSOR, KeycloakRoles.VOLUNTEER]
    }

    def get_queryset(self):
        queryset = super().get_queryset()
        filters = {}
        for filterset_field in self.filterset_fields:
            if self.request.query_params.get(filterset_field):
                filterset_value = self.request.query_params.get(filterset_field)
                if filterset_field == "tags":
                    if not isinstance(filterset_value, list):
                        filterset_value = filterset_value.split(",")
                    filterset_field = "tags__contains"
                filters[filterset_field] = filterset_value
        if filters:
            if "tags__contains" in filters:
                for tag in list(filters["tags__contains"]):
                    filters["tags__contains"] = tag
                    queryset = queryset.filter(**filters)
            else:
                queryset = queryset.filter(**filters)
        return queryset

    def _iterate_hardware_count(self, hardware_type, event):
        hardware_devices_available, hardware_devices_checked_out, hardware_devices_total = hardware_count(hardware_type, event)
        hardware_type.available = hardware_devices_available
        hardware_type.checked_out = hardware_devices_checked_out
        hardware_type.total = hardware_devices_total

    def retrieve(self, request, pk=None):
        event = self.get_event()
        hardware_type = get_object_or_404(Hardware.objects.for_event(event), pk=pk)
        self._iterate_hardware_count(hardware_type, event)
        hardware_type.hardware_devices = HardwareDevice.objects.for_event(event).filter(
            hardware=hardware_type)
        serializer = HardwareCountDetailSerializer(hardware_type)
        return Response(serializer.data)

    def list(self, request):
        event = self.get_event()
        hardware_types = self.get_queryset()
        for hardware_type in hardware_types:
            self._iterate_hardware_count(hardware_type, event)
        serializer = HardwareCountSerializer(hardware_types, many=True)
        return Response(status=200, data=serializer.data)

    def get_serializer_class(self):
        if self.action == 'create':
            return HardwareCreateSerializer
        elif self.action in ("update", "partial_update"):
            return HardwareCreateSerializer
        elif self.action == 'list':
            return HardwareCountSerializer
        elif self.action == 'retrieve':
            return HardwareCountDetailSerializer
        return HardwareSerializer


class HardwareDeviceViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows individual hardware devices to be viewed or edited.
    """
    queryset = HardwareDevice.objects.all()
    permission_classes = [permissions.AllowAny]
    filterset_class = HardwareDeviceFilter
    keycloak_roles = {
        'GET': [KeycloakRoles.ATTENDEE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER],
        'POST': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER],
        'DELETE': [KeycloakRoles.ADMIN, KeycloakRoles.VOLUNTEER],
        'PATCH': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER]
    }

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return HardwareDeviceDetailSerializer
        return HardwareDeviceSerializer


class HardwareRequestsViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows hardware device requests from participants to be viewed or edited.
    """
    queryset = HardwareRequest.objects.all()
    permission_classes = [permissions.AllowAny]
    filterset_class = HardwareRequestFilter
    keycloak_roles = {
        "GET": [KeycloakRoles.ATTENDEE, KeycloakRoles.MENTOR, KeycloakRoles.JUDGE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER],
        "POST": [KeycloakRoles.ATTENDEE, KeycloakRoles.MENTOR, KeycloakRoles.JUDGE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER],
        "PATCH": [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN, KeycloakRoles.ATTENDEE, KeycloakRoles.VOLUNTEER],
        "DELETE": [KeycloakRoles.ATTENDEE, KeycloakRoles.MENTOR, KeycloakRoles.JUDGE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER]
    }

    def get_serializer_class(self):
        if self.action == 'create':
            return HardwareRequestCreateSerializer
        if self.action == 'partial_update':
            return HardwareRequestSerializer
        if self.action == 'retrieve':
            return HardwareRequestDetailSerializer
        return HardwareRequestListSerializer  # pragma: nocover

    def _iterate_hardware_count(self, hardware_type, event):
        hardware_devices_available, hardware_devices_checked_out, hardware_devices_total = hardware_count(hardware_type, event)
        hardware_type.available = hardware_devices_available
        hardware_type.checked_out = hardware_devices_checked_out
        hardware_type.total = hardware_devices_total

    def retrieve(self, request, pk=None):
        event = self.get_event()
        hardware_request = get_object_or_404(HardwareRequest.objects.for_event(event), pk=pk)
        self._iterate_hardware_count(hardware_request.hardware, event)
        serializer = HardwareRequestDetailSerializer(hardware_request)
        return Response(serializer.data)

    def update(self, request, pk=None, **kwargs):
        event = self.get_event()
        hardware_request = get_object_or_404(HardwareRequest.objects.for_event(event), pk=pk)
        role = check_user(request, hardware_request.requester.id)
        if role != "admin":
            if set(request.data.keys()) != set(["reason"]):
                raise PermissionDenied("Attendee cannot modify anything other than the reason of a request")
        return super().update(request, pk=pk, **kwargs)

    def delete(self, request, pk=None, **kwargs):
        event = self.get_event()
        hardware_request = get_object_or_404(HardwareRequest.objects.for_event(event), pk=pk)
        check_user(request, hardware_request.requester.id,
                   special_roles={KeycloakRoles.MENTOR, KeycloakRoles.JUDGE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER, KeycloakRoles.VOLUNTEER})
        return super().delete(request, pk=pk, **kwargs)


class HardwareDeviceHistoryViewSet(LoggingMixin, viewsets.ModelViewSet):
    """
    API endpoint that allows hardware device historical records to be viewed.
    """
    queryset = HardwareDevice.history.model.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = HardwareDeviceHistorySerializer
    filterset_class = HardwareDeviceHistoryFilter

    def get_queryset(self):
        event = get_active_event()
        if not event:
            return self.queryset.none()
        return self.queryset.filter(event_id=event.id)


class ApplicationQuestionViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows application questions to be viewed or edited.
    Frontend uses this to load dynamic questions for the active event.
    """
    queryset = ConfigurableQuestion.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = ApplicationQuestionSerializer
    filterset_fields = ['question_key', 'parent_question', 'event', 'form_type']
    keycloak_roles = {
        'POST': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'DELETE': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'PATCH': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
    }

    def list(self, request):
        """Return questions for an event, ordered by order field."""
        if event_id := request.query_params.get('event'):
            event = get_object_or_404(Event, pk=event_id)
        else:
            event = get_active_event()

        form_type = request.query_params.get(
            'form_type',
            ConfigurableQuestion.FormType.APPLICATION,
        )
        if form_type not in ConfigurableQuestion.FormType.values:
            return Response(
                {'form_type': 'Invalid form type.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        questions = ConfigurableQuestion.objects.for_event(event).filter(
            form_type=form_type,
        ).prefetch_related(
            'choices',
        ).order_by('order')
        serializer = ApplicationQuestionSerializer(questions, many=True)
        return Response(serializer.data)


class ApplicationQuestionChoiceViewSet(EventScopedLoggingViewSet):
    """
    API endpoint for managing choices for single/multiple choice questions.
    """
    queryset = ConfigurableQuestionChoice.objects.all()
    serializer_class = ApplicationQuestionChoiceSerializer
    permission_classes = [permissions.AllowAny]
    filterset_fields = ['question']
    keycloak_roles = {
        'GET': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'HEAD': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'OPTIONS': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'POST': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'PUT': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'PATCH': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'DELETE': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
    }

    def get_queryset(self):
        if question_id := self.request.query_params.get('question'):
            return ConfigurableQuestionChoice.objects.filter(
                question=question_id,
            ).order_by('order')
        return ConfigurableQuestionChoice.objects.none()



class ApplicationViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows applications to be viewed or edited.
    """
    queryset = Application.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = ApplicationSerializer
    filterset_class = ApplicationFilterSet
    keycloak_roles = {
        'GET': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'DELETE': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'PATCH': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
    }

    def get_queryset(self):
        """Optimize queryset with prefetch for actions that need question responses"""
        queryset = super().get_queryset()

        if self.action in ['list', 'retrieve']:
            queryset = queryset.prefetch_related('question_responses__selected_choices')

        return queryset

    def update(self, request, *args, **kwargs):
        from rest_framework.exceptions import APIException
        import logging

        logger = logging.getLogger(__name__)

        try:
            instance = self.get_object()
            serializer = self.get_serializer(instance, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            self.perform_update(serializer)
            return Response(serializer.data)
        except (APIException, Http404, PermissionDenied):
            # DRF validation/auth/permission errors and 404s - let DRF handle them naturally
            raise
        except ValidationError as e:
            # Django ValidationError - convert to DRF format
            logger.warning(f"Django ValidationError in application update: {e}")
            error_detail = e.message_dict if hasattr(e, 'message_dict') else {"detail": str(e)}
            return Response(error_detail, status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError as e:
            # DB constraint violation - map the constraint name to a friendly message
            diag = getattr(e.__cause__, "diag", None)
            constraint = getattr(diag, "constraint_name", None)
            logger.warning(
                "IntegrityError updating application: constraint=%s detail=%s",
                constraint,
                getattr(diag, "message_detail", None),
            )
            return Response(
                {
                    "detail": APPLICATION_INTEGRITY_ERROR_MESSAGES.get(
                        constraint, "This update conflicts with an existing application."
                    ),
                    "code": constraint,
                },
                status=status.HTTP_409_CONFLICT,
            )
        except Exception:
            # Log the full error for debugging; don't leak internals to the client
            logger.exception("Unexpected error updating application")

            return Response(
                {"detail": "An unexpected error occurred while updating the application."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    def get_serializer_class(self):
        if self.action in ['retrieve', 'list']:
            return ApplicationDetailSerializer
        return ApplicationSerializer

    def retrieve(self, request, pk=None):
        event = self.get_event()
        application = get_object_or_404(
            Application.objects.for_event(event),
            pk=pk
        )
        serializer = ApplicationDetailSerializer(application)
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        """
        Create application and handle dynamic question responses.
        """

        event = get_active_event()
        if not event:
            return Response(
                {"error": "No active event found"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Only checked on create so organizers can still edit applications that
        # were submitted before the setting was turned off.
        if (
            not event.allow_under_18
            and request.data.get('age_group') == Application.AgeGroup.A
        ):
            return Response(
                {'age_group': [f'You must be 18 or older to attend {event.name}.']},
                status=status.HTTP_400_BAD_REQUEST
            )

        dynamic_responses = extract_dynamic_responses(
            request.data,
            event,
            ConfigurableQuestion.FormType.APPLICATION,
        )

        request.data['event'] = event.id

        response = super().create(request, *args, **kwargs)

        if response.status_code == 201:
            application = Application.objects.for_event(
                event
            ).get(id=response.data['id'])

            save_question_responses(
                response_model=ApplicationQuestionResponse,
                parent_field='application',
                parent=application,
                event=event,
                form_type=ConfigurableQuestion.FormType.APPLICATION,
                responses=dynamic_responses,
            )

        return response

@extend_schema(
    methods=['POST'],
    request=QueueRsvpEmailsSerializer,
    responses={202: None},
    description="Queue RSVP emails for the given list of application IDs."
)
@api_view(['POST'])
@keycloak_roles([KeycloakRoles.ADMIN])
def admin_queue_rsvp_emails(request):
    serializer = QueueRsvpEmailsSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    event = get_active_event()
    if not event:
        return Response(
            {'error': 'No active event found'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    application_ids: list = serializer.validated_data['application_ids']
    resend: bool = serializer.validated_data['resend']

    for application_id in application_ids:
        send_rsvp_email(str(event.id), str(application_id), resend=resend)

    return Response(
        {'queued': len(application_ids), 'application_ids': [str(i) for i in application_ids]},
        status=status.HTTP_202_ACCEPTED,
    )



class EventViewSet(LoggingMixin, viewsets.ModelViewSet):
    """
    API endpoint for editing and viewing Events.
    """
    queryset = Event.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = EventSerializer
    filterset_fields = ['is_active', 'id']
    http_method_names = ['get', 'patch', 'post',
                         'head', 'options']
    keycloak_roles = {
        'GET': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'PATCH': [KeycloakRoles.ADMIN],
        'POST': [KeycloakRoles.ADMIN],
    }


class EventTrackViewSet(EventScopedLoggingViewSet):
    """
    API endpoint for event-scoped prize track choices.
    """
    queryset = EventTrack.objects.all()
    serializer_class = EventTrackSerializer
    permission_classes = [permissions.AllowAny]
    filterset_fields = ['event']
    all_roles = [KeycloakRoles.ATTENDEE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER,
                 KeycloakRoles.VOLUNTEER, KeycloakRoles.MENTOR, KeycloakRoles.JUDGE,
                 KeycloakRoles.SPONSOR]
    keycloak_roles = {
        'GET': all_roles,
        'HEAD': all_roles,
        'OPTIONS': all_roles,
        'POST': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'PUT': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'PATCH': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'DELETE': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
    }

    def get_event(self):
        if event_id := self.request.query_params.get('event'):
            return get_object_or_404(Event, pk=event_id)
        return super().get_event()

    def get_queryset(self):
        return EventTrack.objects.for_event(self.get_event())


class EventDestinyHardwareViewSet(EventScopedLoggingViewSet):
    """
    API endpoint for event-scoped hardware track choices.
    """
    queryset = EventDestinyHardware.objects.all()
    serializer_class = EventDestinyHardwareSerializer
    permission_classes = [permissions.AllowAny]
    filterset_fields = ['event']
    all_roles = [KeycloakRoles.ATTENDEE, KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER,
                 KeycloakRoles.VOLUNTEER, KeycloakRoles.MENTOR, KeycloakRoles.JUDGE,
                 KeycloakRoles.SPONSOR]
    keycloak_roles = {
        'GET': all_roles,
        'HEAD': all_roles,
        'OPTIONS': all_roles,
        'POST': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'PUT': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'PATCH': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'DELETE': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
    }

    def get_event(self):
        if event_id := self.request.query_params.get('event'):
            return get_object_or_404(Event, pk=event_id)
        return super().get_event()

    def get_queryset(self):
        return EventDestinyHardware.objects.for_event(self.get_event())


@extend_schema(
    methods=['POST'],
    request=None,
    responses={200: EventSerializer},
    description="Activate an event by its ID"
)
@api_view(['POST'])
@keycloak_roles([KeycloakRoles.ADMIN])
def activate_event(request, event_id):
    if not request.method == 'POST':
        return Response(status=404)

    event = get_object_or_404(Event, pk=event_id)
    event.activate()
    serializer = EventSerializer(event)
    return Response(serializer.data)


class ActiveEventAPIView(LoggingMixin, APIView):
    permission_classes = [permissions.AllowAny]
    keycloak_roles = {}  # no method requires a role → middleware exemption fires

    @extend_schema(
        responses={200: PublicEventSerializer},
        description="Get the active event. Public endpoint.",
    )
    def get(self, request):
        event = get_active_event()
        return Response(PublicEventSerializer(event).data)


@extend_schema(
    methods=['GET'],
    responses={200: EventRsvpAttendeeOptionSerializer(many=True)},
    description=(
        "Returns a minimal list of attendees (id, first_name, last_name, "
        "checked_in_at) from event RSVPs for the active event. Intended for team"
        " attendee picker dropdowns."
    ),
)
@api_view(['GET'])
@keycloak_roles([KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN, KeycloakRoles.VOLUNTEER])
def event_rsvp_attendee_options(request):
    event = get_active_event()
    rsvps = (
        EventRsvp.objects
        .for_event(event)
        .select_related('attendee')
        .exclude(attendee__isnull=True)
    )
    serializer = EventRsvpAttendeeOptionSerializer(rsvps, many=True)
    return Response(serializer.data)


class EventRsvpViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows event RSVPs to be viewed or edited.
    """
    queryset = EventRsvp.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = EventRsvpSerializer
    filterset_fields = ['event', 'attendee', 'participation_class']
    keycloak_roles = {
        'GET': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN, KeycloakRoles.VOLUNTEER],
        'DELETE': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'PATCH': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN, KeycloakRoles.VOLUNTEER],
    }

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return EventRsvpDetailSerializer
        return EventRsvpSerializer

    def list(self, request):
        event = self.get_event()
        event_rsvps = EventRsvp.objects.for_event(event).select_related(
            'application',
            'attendee'
        )

        filters = {}
        for filterset_field in self.filterset_fields:
            if request.query_params.get(filterset_field):
                filterset_value = request.query_params.get(filterset_field)
                filters[filterset_field] = filterset_value

        if filters:
            event_rsvps = event_rsvps.filter(**filters)

        serializer = EventRsvpSerializer(event_rsvps, many=True)
        return Response(serializer.data)

    def retrieve(self, request, pk=None):
        event = self.get_event()
        event_rsvp = get_object_or_404(
            EventRsvp.objects.for_event(event).prefetch_related(
                'question_responses'
            ),
            pk=pk
        )
        serializer = EventRsvpDetailSerializer(event_rsvp)
        return Response(serializer.data)


class UploadedFileViewSet(LoggingMixin, viewsets.ModelViewSet):
    """
    API endpoint that allows files to be viewed or edited.
    """
    queryset = UploadedFile.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = FileUploadSerializer
    filterset_fields = ['claimed']
    keycloak_roles = {
        'GET': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        'DELETE': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        # TODO: implement a better way to handle
        # 'POST': [KeycloakRoles.ATTENDEE, KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN]
    }

    # TODO: finish implementing cache refresh for file uploads
    # def retrieve(self, request, *args, **kwargs):
    #     instance = self.get_object()
    #     if instance.is_expired():
    #         instance.refresh_uri()
    #     serializer = self.get_serializer(instance)
    #     return Response(serializer.data)

    # def create(self, request, *args, **kwargs):
    #     response = super().create(request, *args, **kwargs)
    #     if response.status_code == 201:
    #         instance = UploadedFile.objects.get(id=response.data['id'])
    #         instance.refresh_uri()
    #         response.data['uri'] = instance.uri
    #         response.data['expires_at'] = instance.expires_at
    #     return response


class WorkshopViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows workshops to be viewed or edited.
    """
    queryset = Workshop.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = WorkshopSerializer
    filterset_class = WorkshopFilter


class WorkshopAttendeeViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows workshop attendees to be viewed or edited.
    """
    queryset = WorkshopAttendee.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = WorkshopAttendeeSerializer
    filterset_class = WorkshopAttendeeFilter


def preference_auth(fn):
    def wrapper(self, request, pk=None, **kwargs):
        attendee_preference = get_object_or_404(
            AttendeePreference.objects.for_event(self.get_event()), pk=pk
        )
        check_user(request, attendee_preference.preferer.id)
        return fn(self, request, pk=pk, **kwargs)
    return wrapper


class AttendeePreferenceViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows attendee preferences to be viewed or edited.
    """
    queryset = AttendeePreference.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = AttendeePreferenceSerializer
    filterset_fields = ['preferer', 'preferee', 'preference']

    keycloak_roles = {
        'GET': [KeycloakRoles.ATTENDEE],
        'POST': [KeycloakRoles.ATTENDEE],
        'DELETE': [KeycloakRoles.ATTENDEE],
        'PATCH': [KeycloakRoles.ATTENDEE]
    }

    def list(self, request):
        queryset = self.get_queryset()
        filters = {}
        for filterset_field in self.filterset_fields:
            if request.query_params.get(filterset_field):
                filterset_value = request.query_params.get(filterset_field)
                filters[filterset_field] = filterset_value
        if not any(role in request.roles for role in {KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER}):
            user_id = str(attendee_from_userinfo(request).id)
            if filters.get("preferer") != user_id:
                raise PermissionDenied("Cannot browse other people's preferences")
        if filters:
            queryset = queryset.filter(**filters)
        return Response(status=200, data=AttendeePreferenceSerializer(queryset, many=True).data)

    @preference_auth
    def retrieve(self, request, pk=None, **kwargs):
        return super().retrieve(request, pk=pk, **kwargs)

    @preference_auth
    def update(self, request, pk=None, **kwargs):
        return super().update(request, pk=pk, **kwargs)

    # DRF routes DELETE to destroy(); a method named delete() is never called.
    @preference_auth
    def destroy(self, request, pk=None, **kwargs):
        return super().destroy(request, pk=pk, **kwargs)

    def create(self, request, pk=None, **kwargs):
        event = Event.get_active()
        check_user(request, request.data["preferer"])
        attendee_preference = AttendeePreference(
            preferer=attendee_from_userinfo(request),
            preferee=get_object_or_404(Attendee, id=request.data["preferee"]),
            preference=request.data["preference"],
            event=event
        )
        attendee_preference.save()
        return Response(status=201, data=AttendeePreferenceSerializer(
            attendee_preference
        ).data)


class DestinyTeamViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows Destiny teams to be viewed or edited.
    """
    queryset = DestinyTeam.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = DestinyTeamSerializer
    filterset_fields = ["attendees", "table__number", "track", "round"]
    keycloak_roles = {
        "POST": [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        "PATCH": [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
        "OPTIONS": [KeycloakRoles.ATTENDEE, KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN, KeycloakRoles.VOLUNTEER, KeycloakRoles.MENTOR, KeycloakRoles.JUDGE],
        "GET": [KeycloakRoles.ATTENDEE]
    }

    def get_serializer_class(self):
        if self.action in ("create", "update", "partial_update"):
            return DestinyTeamUpdateSerializer
        return DestinyTeamSerializer


def vibe_auth(fn):
    def wrapper(self, request, pk=None, **kwargs):
        attendee_preference = get_object_or_404(DestinyTeamAttendeeVibe, pk=pk)
        check_user(request, attendee_preference.preferer.id)
        return fn(self, request, pk=pk, **kwargs)
    return wrapper


class DestinyTeamAttendeeVibeViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows Detiny team attendee vibes to be viewed or edited.
    """
    queryset = DestinyTeamAttendeeVibe.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = DestinyTeamAttendeeVibeSerializer
    filterset_fields = ["destiny_team__round", "attendee", "vibe"]
    keycloak_roles = {
        "GET": [KeycloakRoles.ATTENDEE],
        "POST": [KeycloakRoles.ATTENDEE],
        "PATCH": [KeycloakRoles.ATTENDEE],
        "DELETE": [KeycloakRoles.ATTENDEE],
    }

    def list(self, request):
        queryset = self.get_queryset()
        filters = {}
        for filterset_field in self.filterset_fields:
            if request.query_params.get(filterset_field):
                filterset_value = request.query_params.get(filterset_field)
                filters[filterset_field] = filterset_value
        if not any(role in request.roles for role in {KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER}):
            user_id = str(attendee_from_userinfo(request).id)
            if filters.get("attendee") != user_id:
                raise PermissionDenied("Cannot browse other people's vibes")
        if filters:
            queryset = queryset.filter(**filters)
        return Response(status=200, data=DestinyTeamAttendeeVibeSerializer(queryset, many=True).data)

    @vibe_auth
    def retrieve(self, request, pk=None, **kwargs):
        return super().retrieve(request, pk=pk, **kwargs)

    @vibe_auth
    def update(self, request, pk=None, **kwargs):
        return super().update(request, pk=pk, **kwargs)

    @vibe_auth
    def delete(self, request, pk=None, **kwargs):
        return super().delete(request, pk=pk, **kwargs)

    def create(self, request, pk=None, **kwargs):
        check_user(request, request.data["attendee"])
        return super().create(request, pk=pk, **kwargs)


def lighthouse(request):  # pragma: nocover
    return render(request, "infrastructure/lighthouse.html")


def lighthouse_table(request, table_number):  # pragma: nocover
    return render(
        request, "infrastructure/lighthouse_table.html", {"table_number": table_number}
    )


class SponsorViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows sponsors to be viewed or edited.
    """
    queryset = Sponsor.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = SponsorSerializer
    keycloak_roles = {
        'GET': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'POST': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'PATCH': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'DELETE': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
    }


class SponsorEventEngagementViewSet(EventScopedLoggingViewSet):
    """
    API endpoint that allows sponsor event engagements to be viewed or edited.
    """
    queryset = SponsorEventEngagement.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = SponsorEventEngagementSerializer
    filterset_fields = ['sponsor', 'event']
    keycloak_roles = {
        'GET': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'POST': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'PATCH': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
        'DELETE': [KeycloakRoles.ADMIN, KeycloakRoles.ORGANIZER],
    }

    def get_event(self):
        if event_id := self.request.query_params.get('event'):
            return get_object_or_404(Event, pk=event_id)
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            if event_id := self.request.data.get('event'):
                return get_object_or_404(Event, pk=event_id)
        return super().get_event()

    def get_queryset(self):
        queryset = SponsorEventEngagement.objects.all()
        if self.action == 'list':
            return queryset.filter(event=self.get_event())
        return queryset

    def create(self, request, *args, **kwargs):
        if not request.data.get('event'):
            request.data['event'] = str(self.get_event().id)
        return super().create(request, *args, **kwargs)


def _requesting_attendee(request):
    try:
        return attendee_from_userinfo(request)
    except (AttributeError, Http404):
        return None


def _gavel_error(error):
    return Response(error.to_response(), status=error.status_code)


# Errors from the Gavel endpoints. 400, 404 and 409 come from Gavel and are
# passed through with its "code" and "details"; 502 means Gavel was unreachable
# or misbehaved, 503 that sync isn't configured.
GAVEL_ERROR_RESPONSES = {
    status_code: GavelErrorSerializer for status_code in (400, 404, 409, 502, 503)
}


@extend_schema(
    methods=['GET'],
    responses={200: GavelSyncStatusSerializer, 502: GavelErrorSerializer, 503: GavelErrorSerializer},
    description="What's currently in Gavel for the event, plus the history of syncs and clears",
)
@extend_schema(
    methods=['POST'],
    request=GavelSyncRequestSerializer,
    responses={200: GavelSyncResultSerializer, **GAVEL_ERROR_RESPONSES},
    description=(
        "Push the event's projects and judges to Gavel. With dry_run, returns what "
        "would change without changing anything. Returns Gavel's sync result. "
        "A 409 with code deactivation_confirmation_required lists records the sync "
        "would deactivate; approve them in allow_deactivate and retry."
    ),
)
@api_view(['GET', 'POST'])
@keycloak_roles([KeycloakRoles.GAVEL])
def gavel_sync_view(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    if request.method == 'GET':
        history = GavelSyncLog.objects.for_event(event).select_related('triggered_by')
        try:
            summary = gavel_sync.get_event_summary(event)
        except gavel_sync.GavelSyncError as e:
            return _gavel_error(e)
        return Response(GavelSyncStatusSerializer({
            "gavel": summary,
            "gavel_admin_url": gavel_sync.gavel_admin_url(),
            "history": history,
        }).data)

    options = GavelSyncRequestSerializer(data=request.data)
    options.is_valid(raise_exception=True)
    try:
        result = gavel_sync.sync_event(
            event, triggered_by=_requesting_attendee(request), **options.validated_data
        )
    except gavel_sync.GavelSyncError as e:
        return _gavel_error(e)
    return Response(result)


@extend_schema(
    request=GavelInviteRequestSerializer,
    responses={200: GavelInviteResultSerializer, **GAVEL_ERROR_RESPONSES},
    description=(
        "Have Gavel email login links to the event's active judges: specific ones by "
        'attendee ID, or {"only": "unsent"} for every judge whose invite is pending or '
        "failed. A 409 with code email_disabled means Gavel has email turned off."
    ),
)
@api_view(['POST'])
@keycloak_roles([KeycloakRoles.GAVEL])
def gavel_invites_view(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    body = GavelInviteRequestSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    try:
        result = gavel_sync.send_invites(event, body.validated_data)
    except gavel_sync.GavelSyncError as e:
        return _gavel_error(e)
    return Response(result)


@extend_schema(
    request=GavelEventStateRequestSerializer,
    responses={200: GavelEventSummarySerializer, **GAVEL_ERROR_RESPONSES},
    description=(
        "Open or close judging for the event in Gavel, or archive it. New events start "
        "closed. Archiving closes judging and stops the event's login links working. "
        "A 409 with code event_archived means it has to be unarchived first."
    ),
)
@api_view(['POST'])
@keycloak_roles([KeycloakRoles.GAVEL])
def gavel_state_view(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    body = GavelEventStateRequestSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    try:
        result = gavel_sync.set_event_state(event, body.validated_data)
    except gavel_sync.GavelSyncError as e:
        return _gavel_error(e)
    return Response(result)


@extend_schema(
    methods=['POST'],
    request=None,
    responses={200: GavelClearResultSerializer, **GAVEL_ERROR_RESPONSES},
    description=(
        "Remove the event's projects and judges from Gavel. Records that already have "
        "votes are disabled instead of deleted. Returns Gavel's clear result."
    ),
)
@api_view(['POST'])
@keycloak_roles([KeycloakRoles.GAVEL])
def gavel_clear_view(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    try:
        result = gavel_sync.clear_event(event, triggered_by=_requesting_attendee(request))
    except gavel_sync.GavelSyncError as e:
        return _gavel_error(e)
    return Response(result)


# Not wrapped in LoggingMixin: it is read-only and its responses (JSON or CSV)
# are large aggregates that add nothing useful to the request log.
class ApplicationWeeklyStatsView(APIView):
    """
    Week-by-week application counts for a focus event compared against other
    events, with running totals and the comparison average.
    """
    permission_classes = [permissions.AllowAny]
    keycloak_roles = {
        'GET': [KeycloakRoles.ORGANIZER, KeycloakRoles.ADMIN],
    }

    @staticmethod
    def _list_param(request, name):
        values = []
        for raw in request.query_params.getlist(name):
            values.extend(v.strip() for v in raw.split(',') if v.strip())
        return values

    @extend_schema(
        parameters=[
            OpenApiParameter('event', OpenApiTypes.UUID, required=True,
                             description='Focus event.'),
            OpenApiParameter('compare', OpenApiTypes.UUID, many=True,
                             description='Events to compare against (repeat or comma-separate).'),
            OpenApiParameter('mode', OpenApiTypes.STR, enum=list(application_stats.MODES),
                             description='calendar: align by ISO week number. '
                                         'relative: align by weeks since applications opened.'),
            OpenApiParameter('participation_class', OpenApiTypes.STR, many=True,
                             enum=list(ParticipationClass.values),
                             description='Only count these participation classes.'),
            OpenApiParameter('group_by', OpenApiTypes.STR,
                             enum=list(application_stats.GROUP_BY_CHOICES),
                             description='Break counts down by participation class.'),
            OpenApiParameter('exclude_weeks', OpenApiTypes.STR, many=True,
                             description='Row keys to drop from running totals and averages.'),
            OpenApiParameter('export', OpenApiTypes.STR, enum=['csv'],
                             description='Return a CSV file instead of JSON.'),
        ],
        responses={200: ApplicationWeeklyStatsSerializer},
    )
    def get(self, request):
        params = request.query_params
        errors = {}

        focus = None
        event_id = params.get('event')
        if not event_id:
            errors['event'] = 'This parameter is required.'
        else:
            try:
                focus = Event.objects.get(pk=event_id)
            except (Event.DoesNotExist, ValidationError, ValueError):
                errors['event'] = 'Unknown event.'

        compare_ids = list(dict.fromkeys(self._list_param(request, 'compare')))
        try:
            comparisons = list(Event.objects.filter(pk__in=compare_ids))
        except (ValidationError, ValueError):
            comparisons = []
        if len(comparisons) != len(compare_ids):
            errors['compare'] = 'One or more comparison events were not found.'
        order = {str(pk): i for i, pk in enumerate(compare_ids)}
        comparisons.sort(key=lambda e: order.get(str(e.pk), 0))

        mode = params.get('mode', application_stats.MODE_RELATIVE)
        if mode not in application_stats.MODES:
            errors['mode'] = f'Must be one of {list(application_stats.MODES)}.'

        group_by = params.get('group_by', application_stats.GROUP_BY_NONE)
        if group_by not in application_stats.GROUP_BY_CHOICES:
            errors['group_by'] = f'Must be one of {list(application_stats.GROUP_BY_CHOICES)}.'

        classes = self._list_param(request, 'participation_class')
        invalid = [c for c in classes if c not in ParticipationClass.values]
        if invalid:
            errors['participation_class'] = f'Invalid values: {invalid}.'

        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        stats = application_stats.build_weekly_stats(
            focus,
            comparisons,
            mode=mode,
            participation_classes=classes,
            group_by=group_by,
            exclude_weeks=self._list_param(request, 'exclude_weeks'),
        )

        if params.get('export') == 'csv':
            response = HttpResponse(
                application_stats.weekly_stats_to_csv(stats),
                content_type='text/csv',
            )
            response['Content-Disposition'] = (
                f'attachment; filename="application-stats-{mode}.csv"'
            )
            return response

        return Response(ApplicationWeeklyStatsSerializer(stats).data)


# --- Team-formation directory -------------------------------------------------
# Anyone with an RSVP to the event can take part, not only hackers.
TEAM_FORMATION_ROLES = [
    KeycloakRoles.ATTENDEE, KeycloakRoles.MENTOR, KeycloakRoles.JUDGE,
    KeycloakRoles.SPONSOR, KeycloakRoles.VOLUNTEER, KeycloakRoles.ORGANIZER,
    KeycloakRoles.ADMIN, KeycloakRoles.MEDIA,
]


def _own_rsvp(request, event):
    attendee = attendee_from_userinfo(request)
    return get_object_or_404(
        team_directory.rsvps_for_cards(event), attendee=attendee
    )


class TeamFormationPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


def _directory_cards(event, requester, rsvps):
    """Cards for browsing or scanning, flagged with whether each person is
    already in the requester's contacts."""
    cards = team_directory.build_cards(event, rsvps)
    connected = set(
        AttendeePreference.objects.for_event(event)
        .filter(preferer=requester, preferee_id__in=[c['attendee_id'] for c in cards])
        .values_list('preferee_id', flat=True)
    )
    return [{**card, 'connected': card['attendee_id'] in connected} for card in cards]


def _csv_param(request, name):
    values = []
    for raw in request.query_params.getlist(name):
        values.extend(v.strip() for v in raw.split(',') if v.strip())
    return values


class TeamFormationProfileView(LoggingMixin, APIView):
    """The requesting attendee's directory settings for the active event."""
    permission_classes = [permissions.AllowAny]
    keycloak_roles = {
        'GET': TEAM_FORMATION_ROLES,
        'PATCH': TEAM_FORMATION_ROLES,
    }

    @extend_schema(responses={200: TeamFormationProfileSerializer})
    def get(self, request):
        rsvp = _own_rsvp(request, get_active_event())
        return Response(TeamFormationProfileSerializer(rsvp).data)

    @extend_schema(
        request=TeamFormationProfileSerializer,
        responses={200: TeamFormationProfileSerializer},
        description=(
            'Update directory settings. `overrides`, when sent, replaces the '
            'stored overrides. Omit a field (or send null) to use the RSVP value; '
            'send an empty string to show nothing for it.'
        ),
    )
    def patch(self, request):
        rsvp = _own_rsvp(request, get_active_event())
        serializer = TeamFormationProfileSerializer(rsvp, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(TeamFormationProfileSerializer(rsvp).data)


class TeamFormationDirectoryView(LoggingMixin, APIView):
    """People in the active event who chose to be listed, excluding the requester.

    There is no browse-everyone view: without a search or filter the result is
    empty."""
    permission_classes = [permissions.AllowAny]
    keycloak_roles = {'GET': TEAM_FORMATION_ROLES}
    pagination_class = TeamFormationPagination

    @extend_schema(
        parameters=[
            OpenApiParameter('participation_role', OpenApiTypes.STR, many=True,
                             enum=list(ParticipationRole.values),
                             description='Repeat or comma-separate.'),
            OpenApiParameter('participation_class', OpenApiTypes.STR, many=True,
                             enum=list(ParticipationClass.values),
                             description='Repeat or comma-separate.'),
            OpenApiParameter('looking_for_team', OpenApiTypes.BOOL,
                             description='Participants with (false) or without (true) a team.'),
            OpenApiParameter('search', OpenApiTypes.STR, description='Matches first or last name.'),
        ],
        responses={200: DirectoryCardSerializer(many=True)},
    )
    def get(self, request):
        event = get_active_event()
        attendee = attendee_from_userinfo(request)
        looking = request.query_params.get('looking_for_team')
        looking_for_team = None
        if looking is not None and looking != '':
            looking_for_team = looking.lower() in ('true', '1')
        criteria = {
            'participation_roles': _csv_param(request, 'participation_role'),
            'participation_classes': _csv_param(request, 'participation_class'),
            'looking_for_team': looking_for_team,
            'search': request.query_params.get('search', '').strip(),
        }
        rsvps = team_directory.filter_directory(
            team_directory.rsvps_for_cards(event).exclude(attendee=attendee), **criteria
        )
        if all(value in (None, '', []) for value in criteria.values()):
            rsvps = rsvps.none()
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(rsvps, request, view=self)
        cards = _directory_cards(event, attendee, page)
        return paginator.get_paginated_response(DirectoryCardSerializer(cards, many=True).data)


class TeamFormationPersonView(LoggingMixin, APIView):
    """One person's card, e.g. after scanning their badge. Works whether or not
    they are listed in the directory."""
    permission_classes = [permissions.AllowAny]
    keycloak_roles = {'GET': TEAM_FORMATION_ROLES}

    @extend_schema(responses={200: DirectoryCardSerializer})
    def get(self, request, attendee_id):
        event = get_active_event()
        rsvp = get_object_or_404(team_directory.rsvps_for_cards(event), attendee_id=attendee_id)
        card = _directory_cards(event, attendee_from_userinfo(request), [rsvp])[0]
        return Response(DirectoryCardSerializer(card).data)


_CONNECTION_ID = OpenApiParameter('id', OpenApiTypes.UUID, OpenApiParameter.PATH)


class ConnectionViewSet(LoggingMixin, viewsets.ViewSet):
    """The requesting attendee's personal contacts for the active event."""
    permission_classes = [permissions.AllowAny]
    keycloak_roles = {
        'GET': TEAM_FORMATION_ROLES,
        'POST': TEAM_FORMATION_ROLES,
        'PATCH': TEAM_FORMATION_ROLES,
        'DELETE': TEAM_FORMATION_ROLES,
    }
    pagination_class = TeamFormationPagination

    def _own_connections(self, request, event):
        return AttendeePreference.objects.for_event(event).filter(
            preferer=attendee_from_userinfo(request)
        )

    @staticmethod
    def _serialize(event, connections):
        connections = list(connections)
        rsvps = team_directory.rsvps_for_cards(event).filter(
            attendee_id__in=[c.preferee_id for c in connections]
        )
        cards = {
            card['attendee_id']: card
            for card in team_directory.build_cards(event, rsvps)
        }
        return [
            {'id': c.id, 'note': c.note, 'created_at': c.created_at,
             'person': cards[c.preferee_id]}
            for c in connections if c.preferee_id in cards
        ]

    def _serialize_one(self, event, connection):
        serialized = self._serialize(event, [connection])
        if not serialized:
            raise Http404('This person is not attending the event.')
        return serialized[0]

    @extend_schema(
        parameters=[
            OpenApiParameter('search', OpenApiTypes.STR,
                             description='Matches first name, last name or your note.'),
        ],
        responses={200: ConnectionSerializer(many=True)},
    )
    def list(self, request):
        event = get_active_event()
        connections = self._own_connections(request, event).filter(
            # Skip people who are no longer attending so pages stay full.
            preferee_id__in=EventRsvp.objects.for_event(event).values('attendee_id')
        )
        for term in request.query_params.get('search', '').split():
            connections = connections.filter(
                Q(preferee__first_name__icontains=term)
                | Q(preferee__last_name__icontains=term)
                | Q(note__icontains=term)
            )
        connections = connections.order_by(F('created_at').desc(nulls_last=True), 'id')
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(connections, request, view=self)
        return paginator.get_paginated_response(
            ConnectionSerializer(self._serialize(event, page), many=True).data
        )

    @extend_schema(
        request=ConnectionCreateSerializer,
        responses={201: ConnectionSerializer, 200: ConnectionSerializer},
        description='Add someone to your contacts. Adding someone already there returns the existing entry.',
    )
    def create(self, request):
        event = get_active_event()
        payload = ConnectionCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        me = attendee_from_userinfo(request)
        target_id = payload.validated_data['attendee']
        if str(target_id) == str(me.id):
            raise drf_serializers.ValidationError({'attendee': 'You cannot add yourself.'})
        if not EventRsvp.objects.for_event(event).filter(attendee_id=target_id).exists():
            raise drf_serializers.ValidationError(
                {'attendee': 'This person is not attending the event.'}
            )
        connection, created = AttendeePreference.objects.for_event(event).get_or_create(
            event=event, preferer=me, preferee_id=target_id,
            defaults={
                'preference': AttendeePreference.Preference.TBD,
                'note': payload.validated_data['note'],
            },
        )
        data = ConnectionSerializer(self._serialize_one(event, connection)).data
        return Response(data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @extend_schema(
        parameters=[_CONNECTION_ID],
        request=ConnectionUpdateSerializer,
        responses={200: ConnectionSerializer},
    )
    def partial_update(self, request, pk=None):
        event = get_active_event()
        connection = get_object_or_404(self._own_connections(request, event), pk=pk)
        payload = ConnectionUpdateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        connection.note = payload.validated_data['note']
        connection.save(update_fields=['note'])
        return Response(ConnectionSerializer(self._serialize_one(event, connection)).data)

    @extend_schema(parameters=[_CONNECTION_ID], responses={204: None})
    def destroy(self, request, pk=None):
        event = get_active_event()
        connection = get_object_or_404(self._own_connections(request, event), pk=pk)
        connection.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
