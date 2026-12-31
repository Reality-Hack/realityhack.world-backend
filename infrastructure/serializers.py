import pycountry
from django.contrib.auth.models import Group
from rest_framework import fields, serializers
from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema_field
from infrastructure import models, event_context
from infrastructure.utils.reserved_question_keys import get_reserved_question_keys
from infrastructure.models import (INDUSTRIES, MENTOR_HELP_REQUEST_TOPICS,
                                   Application, Attendee, ConfigurableQuestion,
                                   ConfigurableQuestionChoice,
                                   ApplicationQuestionResponse,
                                   AttendeePreference, DestinyHardware,
                                   DestinyTeam, DestinyTeamAttendeeVibe,
                                   EventDestinyHardware, EventTrack,
                                   SponsorEventEngagement,
                                   Hardware, HardwareDevice, HardwareRequest,
                                   HardwareTags, LightHouse, Location,
                                   MentorHelpRequest, ParticipationRole,
                                   Project, Skill, SkillProficiency, Table,
                                   Team, Track, UploadedFile, Workshop,
                                   WorkshopAttendee, Event, EventRsvp, Sponsor)


class EventScopedSerializer(serializers.ModelSerializer):
    """
    Base serializer that automatically scopes foreign key fields to the current event.

    This serializer ensures that when validating foreign key relationships,
    only objects from the current event are considered valid. This is crucial
    for maintaining proper event isolation in the multi-tenant system.

    Usage:
        class MySerializer(EventScopedSerializer):
            class Meta:
                model = MyModel
                fields = ['id', 'name', 'foreign_key_field']
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        event = event_context.get_current_event()

        # Auto-scope fields that have EventScopedManager
        for field_name, field in self.fields.items():
            if isinstance(
                field,
                (
                    serializers.PrimaryKeyRelatedField,
                    serializers.SlugRelatedField,
                ),
            ):
                queryset = field.queryset
                # Check if the queryset has event scoping methods
                if queryset is not None and hasattr(queryset, 'for_event'):
                    if event:
                        field.queryset = queryset.for_event(event)
                    else:
                        # Fallback: allow all events
                        field.queryset = queryset.all_events()


class GroupSerializer(serializers.ModelSerializer):

    class Meta:
        model = Group
        fields = ['id', 'name']


class GroupDetailSerializer(serializers.ModelSerializer):
    # TODO: finish implementing cache refresh for file uploads
    class Meta:
        model = Group
        # remove after change
        fields = ['id', 'name', 'permissions']


class FileUploadSerializer(serializers.ModelSerializer):
    class Meta:
        model = UploadedFile
        fields = "__all__"
    #     fields = ['id', 'file', 'uri', 'claimed', 'expires_at']
    #     read_only_fields = ['uri', 'expires_at']

    # def to_representation(self, instance):
    #     data = super().to_representation(instance)
    #     if instance.is_expired():
    #         instance.refresh_uri()
    #         data['uri'] = instance.uri
    #         data['expires_at'] = instance.expires_at
    #     return data


# TEMPORARY: Application columns that were migrated to configurable questions
# (see APPLICATION_LEGACY_FIELDS in migrate_to_dynamic_questions.py and the
# seeded questions in load_2026_questions.py). They stay on the model only to
# defer the destructive migration, so they're hidden from the API. Serializers
# using "__all__" can't comment fields out one by one, so they use `exclude`
# with this list instead. Remove with the legacy columns.
MIGRATED_APPLICATION_FIELDS = [
    "theme_essay",
    "theme_essay_follow_up",
    "theme_interest_track_one",
    "theme_interest_track_two",
    "theme_detail_one",
    "theme_detail_two",
    "theme_detail_three",
    "hardware_hack_interest",
    "hardware_hack_detail",
]


class ApplicationSerializer(EventScopedSerializer):
    gender_identity = fields.MultipleChoiceField(
        choices=Application.GenderIdentities.choices,
    )
    nationality = fields.MultipleChoiceField(
        choices=[(x.alpha_2, x.name) for x in pycountry.countries],
    )
    current_country = fields.MultipleChoiceField(
        choices=[(x.alpha_2, x.name) for x in pycountry.countries]
    )
    race_ethnic_group = fields.MultipleChoiceField(
        choices=Application.RaceEthnicGroups.choices,
    )
    previous_participation = fields.MultipleChoiceField(
        choices=Application.PreviousParticipation.choices,
    )
    heard_about_us = fields.MultipleChoiceField(
        choices=Application.HeardAboutUs.choices,
    )
    digital_designer_skills = fields.MultipleChoiceField(
        choices=Application.DigitalDesignerProficientSkills.choices,
    )
    age_group = fields.ChoiceField(
        choices=Application.AgeGroup.choices,
    )
    industry = fields.MultipleChoiceField(choices=INDUSTRIES)

    class Meta:
        model = Application
        exclude = MIGRATED_APPLICATION_FIELDS


class ApplicationQuestionChoiceSerializer(serializers.ModelSerializer):
    """Serializer for question choices"""
    question = serializers.PrimaryKeyRelatedField(
        queryset=ConfigurableQuestion.objects.all_events(),
    )

    class Meta:
        model = ConfigurableQuestionChoice
        fields = ['id', 'question', 'choice_key', 'choice_text', 'order']


class ApplicationQuestionSerializer(EventScopedSerializer):
    """Serializer for application questions with nested choices"""
    choices = ApplicationQuestionChoiceSerializer(many=True, read_only=True)

    def validate(self, attrs):
        attrs = super().validate(attrs)

        instance = self.instance
        question_key = attrs.get(
            'question_key', getattr(instance, 'question_key', None)
        )
        form_type = attrs.get(
            'form_type',
            getattr(instance, 'form_type', ConfigurableQuestion.FormType.APPLICATION),
        )

        # Only check keys being introduced, so existing questions that predate
        # this validation can still be edited (e.g. to rename the key).
        is_new_key = (
            instance is None
            or question_key != instance.question_key
            or form_type != instance.form_type
        )
        if (
            question_key
            and is_new_key
            and question_key in get_reserved_question_keys(form_type)
        ):
            form_label = ConfigurableQuestion.FormType(form_type).label
            raise serializers.ValidationError({
                'question_key': (
                    f'"{question_key}" is a built-in {form_label} field. '
                    f'Question keys are removed from the {form_label} payload '
                    'before saving, so using it would stop that field from '
                    'being saved. Choose a different key.'
                )
            })

        return attrs

    class Meta:
        model = ConfigurableQuestion
        fields = [
            'id', 'question_key', 'question_text', 'question_type',
            'order', 'required', 'parent_question', 'trigger_choices',
            'choices', 'max_length', 'min_length', 'form_type',
            'placeholder_text', 'created_at', 'updated_at'
        ]


class ApplicationResponseSerializer(serializers.ModelSerializer):
    """Serializer for application responses with snapshots"""
    selected_choice_keys = serializers.SerializerMethodField()

    class Meta:
        model = ApplicationQuestionResponse
        fields = [
            'id', 'question', 'question_text_snapshot',
            'choices_snapshot', 'selected_keys_snapshot',
            'selected_choice_keys',
            'text_response',
            'text_response_snapshot',
            'created_at', 'updated_at'
        ]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_selected_choice_keys(self, obj):
        """Get the selected choice keys (for convenience)"""
        return obj.selected_keys_snapshot

    def validate(self, data):
        """Validate based on question type"""
        question = data.get('question')

        if question.question_type in ['T', 'L']:
            # Text question validation
            if not data.get('text_response') and question.required:
                raise serializers.ValidationError(
                    "Text response is required for this question"
                )
            if data.get('selected_choices'):
                raise serializers.ValidationError(
                    "Choice selection not allowed for text questions"
                )
        else:
            # Choice question validation
            if data.get('text_response'):
                raise serializers.ValidationError(
                    "Text response not allowed for choice questions"
                )

        return data


class ApplicationDetailSerializer(EventScopedSerializer):
    """Detailed application serializer with question responses"""
    gender_identity = fields.MultipleChoiceField(
        choices=Application.GenderIdentities.choices,
    )
    nationality = fields.MultipleChoiceField(
        choices=[(x.alpha_2, x.name) for x in pycountry.countries],
    )
    current_country = fields.MultipleChoiceField(
        choices=[(x.alpha_2, x.name) for x in pycountry.countries],
    )
    race_ethnic_group = fields.MultipleChoiceField(choices=Application.RaceEthnicGroups)
    previous_participation = fields.MultipleChoiceField(
        choices=Application.PreviousParticipation,
    )
    heard_about_us = fields.MultipleChoiceField(
        choices=Application.HeardAboutUs.choices,
    )
    digital_designer_skills = fields.MultipleChoiceField(
        choices=Application.DigitalDesignerProficientSkills.choices,
    )
    industry = fields.MultipleChoiceField(choices=INDUSTRIES)
    question_responses = ApplicationResponseSerializer(many=True, read_only=True)

    class Meta:
        model = Application
        exclude = MIGRATED_APPLICATION_FIELDS


class EventSerializer(serializers.ModelSerializer):
    # (start field, end field) pairs where the end must come after the start.
    # Mentor/judging windows are intentionally not bound to the event window.
    DATE_RANGES = [
        ('start_date', 'end_date'),
        ('mentor_start_date', 'mentor_end_date'),
        ('judging_start_date', 'judging_end_date'),
        ('applications_open_at', 'applications_close_at'),
    ]

    class Meta:
        model = Event
        fields = "__all__"

    def validate(self, attrs):
        attrs = super().validate(attrs)
        errors = {}
        for start_field, end_field in self.DATE_RANGES:
            start = attrs.get(start_field, getattr(self.instance, start_field, None))
            end = attrs.get(end_field, getattr(self.instance, end_field, None))
            if start and end and end <= start:
                errors[end_field] = f"Must be after {start_field}."
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class PublicEventSerializer(serializers.ModelSerializer):
    """Slim read-only event serializer safe for unauthenticated responses."""
    class Meta:
        model = Event
        fields = [
            'id', 'name', 'start_date', 'end_date', 'timezone',
            'mentor_start_date', 'mentor_end_date',
            'judging_start_date', 'judging_end_date',
            'rsvp_deadline', 'discord_url', 'special_tracks_url',
            'parent_consent_form_url', 'discounts_page_url',
            'visa_support_form_url', 'allow_under_18',
            'require_table_for_registration', 'require_table_for_census',
            'max_team_tracks', 'max_team_technology_tracks', 'pencils_down',
        ]


class EventTrackSerializer(serializers.ModelSerializer):
    sponsor_companies = serializers.PrimaryKeyRelatedField(
        queryset=Sponsor.objects.all(), many=True, required=False
    )

    class Meta:
        model = EventTrack
        fields = ['id', 'code', 'name', 'order', 'sponsor_companies']

    def _set_sponsor_companies(self, instance, sponsor_companies):
        instance.sponsor_companies.set(sponsor_companies)

    def create(self, validated_data):
        sponsor_companies = validated_data.pop('sponsor_companies', None)
        instance = super().create(validated_data)
        if sponsor_companies is not None:
            self._set_sponsor_companies(instance, sponsor_companies)
        return instance

    def update(self, instance, validated_data):
        sponsor_companies = validated_data.pop('sponsor_companies', None)
        instance = super().update(instance, validated_data)
        if sponsor_companies is not None:
            self._set_sponsor_companies(instance, sponsor_companies)
        return instance


class EventDestinyHardwareSerializer(serializers.ModelSerializer):
    sponsor_companies = serializers.PrimaryKeyRelatedField(
        queryset=Sponsor.objects.all(), many=True, required=False
    )

    class Meta:
        model = EventDestinyHardware
        fields = ['id', 'code', 'name', 'order', 'sponsor_companies']

    def _set_sponsor_companies(self, instance, sponsor_companies):
        instance.sponsor_companies.set(sponsor_companies)

    def create(self, validated_data):
        sponsor_companies = validated_data.pop('sponsor_companies', None)
        instance = super().create(validated_data)
        if sponsor_companies is not None:
            self._set_sponsor_companies(instance, sponsor_companies)
        return instance

    def update(self, instance, validated_data):
        sponsor_companies = validated_data.pop('sponsor_companies', None)
        instance = super().update(instance, validated_data)
        if sponsor_companies is not None:
            self._set_sponsor_companies(instance, sponsor_companies)
        return instance


class AttendeeSerializer(serializers.ModelSerializer):
    intended_tracks = fields.MultipleChoiceField(choices=Track.choices)
    prefers_destiny_hardware = fields.MultipleChoiceField(
        choices=DestinyHardware.choices,
    )
    intended_event_tracks = serializers.SerializerMethodField()
    prefers_event_destiny_hardware = serializers.SerializerMethodField()

    def get_intended_event_tracks(self, obj):
        """Properly scope EventTrack query to avoid EventScopingError."""
        tracks = obj.intended_event_tracks.all_events().all()
        return EventTrackSerializer(tracks, many=True).data

    def get_prefers_event_destiny_hardware(self, obj):
        """Properly scope EventDestinyHardware query to avoid EventScopingError."""
        hardware = obj.prefers_event_destiny_hardware.all_events().all()
        return EventDestinyHardwareSerializer(hardware, many=True).data

    class Meta:
        model = Attendee
        fields = ['id', 'first_name', 'last_name', 'participation_role',
                  'profile_image', 'initial_setup', 'guardian_of', 'sponsor_handler',
                  'prefers_destiny_hardware', 'intended_hardware_hack',
                  'communications_platform_username', 'email', 'intended_tracks',
                  'participation_class', 'initial_setup', 'profile_image',
                  'intended_event_tracks', 'prefers_event_destiny_hardware',
                  'created_at', 'updated_at', 'checked_in_at']


class AttendeeListSerializer(serializers.ModelSerializer):
    intended_tracks = fields.MultipleChoiceField(choices=Track.choices)
    prefers_destiny_hardware = fields.MultipleChoiceField(
        choices=DestinyHardware.choices
    )
    intended_event_tracks = serializers.SerializerMethodField()
    prefers_event_destiny_hardware = serializers.SerializerMethodField()

    def get_intended_event_tracks(self, obj):
        """Properly scope EventTrack query to avoid EventScopingError."""
        tracks = obj.intended_event_tracks.all_events().all()
        return EventTrackSerializer(tracks, many=True).data

    def get_prefers_event_destiny_hardware(self, obj):
        """Properly scope EventDestinyHardware query to avoid EventScopingError."""
        hardware = obj.prefers_event_destiny_hardware.all_events().all()
        return EventDestinyHardwareSerializer(hardware, many=True).data

    class Meta:
        model = Attendee
        fields = ['id', 'first_name', 'last_name', 'participation_role',
                  'checked_in_at', 'profile_image', 'initial_setup',
                  'guardian_of', 'sponsor_handler', 'prefers_destiny_hardware',
                  'communications_platform_username', 'intended_tracks',
                  'intended_hardware_hack', 'participation_class',
                  'initial_setup', 'profile_image',
                  'intended_event_tracks', 'prefers_event_destiny_hardware',
                  'created_at', 'updated_at']


class DiscordUsernameRoleSerializer(serializers.ModelSerializer):

    class Meta:
        model = Attendee
        fields = [
            'communications_platform_username', 'participation_role',
            'participation_class',
        ]


class AttendeeRSVPCreateSerializer(EventScopedSerializer):
    dietary_restrictions = fields.MultipleChoiceField(
        choices=models.DietaryRestrictions.choices,
    )
    dietary_allergies = fields.MultipleChoiceField(
        choices=models.DietaryAllergies.choices,
    )

    class Meta:
        model = Attendee
        fields = [
            "id", "first_name", "last_name", "participation_role",
            'profile_image', "authentication_id",
            "application", "bio", "email", "shirt_size",
            "communications_platform_username",
            "dietary_restrictions", "dietary_restrictions_other",
            "dietary_allergies", "dietary_allergies_other",
            "additional_accommodations",
            "us_visa_support_is_required",  "us_visa_letter_of_invitation_required",
            "us_visa_support_full_name", "us_visa_support_document_number",
            "us_visa_support_national_identification_document_type",
            "us_visa_support_citizenship", "us_visa_support_address",
            "under_18_by_date", "parental_consent_form_signed",
            "agree_to_media_release", "agree_to_liability_release",
            "agree_to_rules_code_of_conduct",
            "emergency_contact_name", "personal_phone_number",
            "emergency_contact_phone_number", "emergency_contact_email",
            "emergency_contact_relationship",
            "app_in_store", "currently_build_for_xr", "currently_use_xr",
            "non_xr_talents", "ar_vr_ap_in_store",
            "reality_hack_project_to_product",
            "participation_class",
        ]


class AttendeeRSVPSerializer(EventScopedSerializer):
    dietary_restrictions = fields.MultipleChoiceField(
        choices=models.DietaryRestrictions.choices,
    )
    dietary_allergies = fields.MultipleChoiceField(
        choices=models.DietaryAllergies.choices,
    )

    class Meta:
        model = Attendee
        fields = [
            "id", "first_name", "last_name", "participation_role",
            "profile_image", "initial_setup", 'guardian_of', 'sponsor_handler',
            "application", "bio", "email", "shirt_size",
            "dietary_restrictions", "dietary_restrictions_other",
            "dietary_allergies", "dietary_allergies_other",
            "additional_accommodations", 'checked_in_at',
            "us_visa_support_is_required",  "us_visa_letter_of_invitation_required",
            "us_visa_support_full_name", "us_visa_support_document_number",
            "us_visa_support_national_identification_document_type",
            "us_visa_support_citizenship", "us_visa_support_address",
            "under_18_by_date", "parental_consent_form_signed",
            "agree_to_media_release", "agree_to_liability_release",
            "emergency_contact_name", "personal_phone_number",
            "emergency_contact_phone_number", "emergency_contact_email",
            "emergency_contact_relationship",
            "agree_to_rules_code_of_conduct",
            "communications_platform_username",
            "app_in_store", "currently_build_for_xr", "currently_use_xr",
            "non_xr_talents", "ar_vr_ap_in_store",
            "reality_hack_project_to_product",
            "participation_class"
        ]


class SkillSerializer(EventScopedSerializer):
    class Meta:
        model = Skill
        fields = ['id', 'name']


class SkillProficiencyDetailSerializer(serializers.ModelSerializer):
    attendee = AttendeeSerializer()
    skill = SkillSerializer()

    class Meta:
        model = SkillProficiency
        fields = ['id', 'skill', 'proficiency', 'attendee',
                  'created_at', 'updated_at']


class SkillProficiencySerializer(EventScopedSerializer):
    class Meta:
        model = SkillProficiency
        fields = ['id', 'skill', 'proficiency', 'attendee',
                  'created_at', 'updated_at']


class SkillProficiencyCreateSerializer(EventScopedSerializer):

    class Meta:
        model = SkillProficiency
        fields = ['id', 'skill', 'proficiency', 'attendee']


class SkillProficiencyAttendeeSerializer(serializers.ModelSerializer):
    skill = SkillSerializer()

    class Meta:
        model = SkillProficiency
        fields = ['id', 'skill', 'proficiency']


class LocationSerializer(EventScopedSerializer):
    class Meta:
        model = Location
        fields = ['id', 'building', 'room',
                  'created_at', 'updated_at']


class TableSerializer(EventScopedSerializer):
    is_claimed = serializers.SerializerMethodField()
    location = LocationSerializer()

    def get_is_claimed(self, obj) -> bool:
        return hasattr(obj, 'team') and obj.team is not None

    class Meta:
        model = Table
        fields = ['id', 'number', 'location', 'created_at', 'updated_at', 'is_claimed', 'notes', 'floor']


class TableTruncatedSerializer(EventScopedSerializer):
    class Meta:
        model = Table
        fields = ['id']


class TeamTableSerializer(serializers.ModelSerializer):
    location = LocationSerializer()

    class Meta:
        model = Table
        fields = ['id', 'number', 'location', 'created_at', 'updated_at']


class ProjectSerializer(EventScopedSerializer):
    class Meta:
        model = Project
        fields = ['id', 'name', 'repository_location', 'description',
                  'submission_location', 'team', 'created_at',
                  'updated_at', 'census_taker_name', 'census_location_override',
                  'team_primary_contact']


class LightHouseSerializer(EventScopedSerializer):
    table = serializers.IntegerField()

    class Meta:
        model = LightHouse
        fields = ['id', 'table', 'ip_address', 'mentor_requested',
                  'announcement_pending']


def serialize_lighthouse(lighthouse):
    return LightHouseSerializer({
            "id": lighthouse.id,
            "table": lighthouse.table.number,
            "ip_address": lighthouse.ip_address,
            "mentor_requested": lighthouse.mentor_requested,
            "announcement_pending": lighthouse.announcement_pending
        })


class MentorHelpRequestSerializer(EventScopedSerializer):
    topic = fields.MultipleChoiceField(choices=MENTOR_HELP_REQUEST_TOPICS)

    class Meta:
        model = MentorHelpRequest
        fields = ['id', 'title', 'description', 'team', 'category', 'topic',
                  'reporter', 'mentor', 'status', 'category_specialty', 'topic_other',
                  'created_at', 'updated_at', 'reporter_location']


class HelpRequestReporterSerializer(serializers.ModelSerializer):
    class Meta:
        model = Attendee
        fields = ['id', 'first_name', 'last_name']


class HelpRequestTeamLocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Location
        fields = ['id', 'building', 'room']


class HelpRequestTableSerializer(serializers.ModelSerializer):
    location = HelpRequestTeamLocationSerializer()

    class Meta:
        model = Table
        fields = ['id', 'number', 'location']


class HelpRequestTeamSerializer(serializers.ModelSerializer):
    table = HelpRequestTableSerializer()

    class Meta:
        model = Team
        fields = ['id', 'name', 'table']


class MentorHelpRequestReadSerializer(MentorHelpRequestSerializer):
    team = HelpRequestTeamSerializer()
    reporter = HelpRequestReporterSerializer()


class MentorHelpRequestHistorySerializer(serializers.ModelSerializer):
    topic = fields.MultipleChoiceField(choices=MENTOR_HELP_REQUEST_TOPICS)

    class Meta:
        model = MentorHelpRequest.history.model
        fields = ['history_id', 'id', 'title', 'description', 'team', 'category', 'topic',
                  'reporter', 'mentor', 'status', 'category_specialty', 'topic_other',
                  'created_at', 'updated_at']


class AttendeeNameSerializer(serializers.ModelSerializer):
    profile_image = FileUploadSerializer(read_only=True)

    class Meta:
        model = Attendee
        fields = [
            'id', 'first_name', 'last_name', 'participation_role',
            'profile_image', "email"
        ]


class EventRsvpSerializer(EventScopedSerializer):
    application = ApplicationSerializer(read_only=True)
    attendee = AttendeeNameSerializer(read_only=True)

    dietary_restrictions = fields.MultipleChoiceField(
        choices=models.DietaryRestrictions.choices,
    )
    dietary_allergies = fields.MultipleChoiceField(
        choices=models.DietaryAllergies.choices
    )
    intended_event_tracks = serializers.SerializerMethodField()
    prefers_event_destiny_hardware = serializers.SerializerMethodField()

    def get_intended_event_tracks(self, obj):
        """Properly scope EventTrack query to avoid EventScopingError."""
        tracks = obj.intended_event_tracks.all_events().filter(event=obj.event)
        return EventTrackSerializer(tracks, many=True).data

    def get_prefers_event_destiny_hardware(self, obj):
        """Properly scope EventDestinyHardware query to avoid EventScopingError."""
        hardware = obj.prefers_event_destiny_hardware.all_events().filter(event=obj.event)
        return EventDestinyHardwareSerializer(hardware, many=True).data

    class Meta:
        model = EventRsvp
        fields = [
            "id", "participation_role", "event",
            "application", "shirt_size",
            "attendee", "application",
            "communication_platform_username",
            "dietary_restrictions", "dietary_restrictions_other",
            "dietary_allergies", "dietary_allergies_other",
            "additional_accommodations",
            "us_visa_support_is_required",  "us_visa_letter_of_invitation_required",
            "us_visa_support_full_name", "us_visa_support_document_number",
            "us_visa_support_national_identification_document_type",
            "us_visa_support_citizenship", "us_visa_support_address",
            "under_18_by_date", "parental_consent_form_signed",
            "agree_to_media_release", "agree_to_liability_release",
            "agree_to_rules_code_of_conduct",
            "emergency_contact_name", "personal_phone_number",
            "emergency_contact_phone_number", "emergency_contact_email",
            "emergency_contact_relationship",
            "app_in_store", "currently_build_for_xr", "currently_use_xr",
            "non_xr_talents", "ar_vr_ap_in_store",
            "reality_hack_project_to_product",
            "participation_class", "sponsor_company",
            "checked_in_at",
            "intended_event_tracks", "prefers_event_destiny_hardware"
        ]


class RsvpResponseSerializer(ApplicationResponseSerializer):
    """Serializer for RSVP question responses with snapshots"""

    class Meta(ApplicationResponseSerializer.Meta):
        model = models.RsvpQuestionResponse


# remove attendee
class EventRsvpDetailSerializer(EventRsvpSerializer):

    attendee = AttendeeNameSerializer()
    question_responses = RsvpResponseSerializer(many=True, read_only=True)

    class Meta:
        model = EventRsvp
        fields = EventRsvpSerializer.Meta.fields + [
            "created_at", "updated_at", "question_responses",
            "application", "attendee", "shirt_size",
            "communication_platform_username", "us_visa_support_is_required",
            "emergency_contact_name", "emergency_contact_phone_number",
            "under_18_by_date",
        ]


class EventRsvpSummarySerializer(EventScopedSerializer):
    class Meta:
        model = EventRsvp
        fields = [
            "id", "event", "shirt_size", "checked_in_at",
            "communication_platform_username",
            "participation_class", "sponsor_company",
            "directory_listed",
        ]
        # Changed only through /team-formation/profile/me/.
        read_only_fields = ["directory_listed"]


class EventRsvpAttendeeOptionSerializer(serializers.Serializer):
    """Minimal attendee data needed for team attendee picker dropdowns."""
    id = serializers.UUIDField(source='attendee.id')
    first_name = serializers.CharField(source='attendee.first_name')
    last_name = serializers.CharField(source='attendee.last_name')
    checked_in_at = serializers.DateTimeField(allow_null=True)


class TableNumberSerializer(serializers.ModelSerializer):

    class Meta:
        model = Table
        fields = ['id', 'number']


class TeamProjectSerializer(serializers.ModelSerializer):
    class Meta:
        model = Project
        fields = ['id', 'name', 'repository_location', 'submission_location',
                  'census_location_override', 'census_taker_name',
                  'team_primary_contact', 'description', 'created_at', 'updated_at']


class TeamSerializer(EventScopedSerializer):
    project = TeamProjectSerializer()
    event_tracks = serializers.SerializerMethodField()
    event_destiny_hardware = serializers.SerializerMethodField()

    class Meta:
        model = Team
        fields = ['id', 'number', 'name', 'attendees', 'table',
                  'tracks', 'destiny_hardware', 'team_description',
                  'created_at', 'updated_at', 'project', 'startup_hack',
                  'community_hack', 'hardware_hack', 'event_tracks',
                  'event_destiny_hardware']

    def get_event_tracks(self, obj):
        """Properly scope EventTrack query to avoid EventScopingError."""
        tracks = obj.event_tracks.all_events().all()
        return EventTrackSerializer(tracks, many=True).data

    def get_event_destiny_hardware(self, obj):
        """Properly scope EventDestinyHardware query to avoid EventScopingError."""
        hardware = obj.event_destiny_hardware.all_events().all()
        return EventDestinyHardwareSerializer(hardware, many=True).data


class TeamLightHouseSerializer(serializers.ModelSerializer):
    class Meta:
        model = LightHouse
        fields = ['id', 'announcement_pending', 'mentor_requested',
                  'created_at', 'updated_at']


class TeamDetailSerializer(serializers.ModelSerializer):
    table = TeamTableSerializer()
    project = TeamProjectSerializer()
    lighthouse = TeamLightHouseSerializer()
    attendees = AttendeeNameSerializer(many=True)
    event_tracks = serializers.SerializerMethodField()
    event_destiny_hardware = serializers.SerializerMethodField()

    def get_event_tracks(self, obj):
        """Properly scope EventTrack query to avoid EventScopingError."""
        tracks = obj.event_tracks.all_events().all()
        return EventTrackSerializer(tracks, many=True).data

    def get_event_destiny_hardware(self, obj):
        """Properly scope EventDestinyHardware query to avoid EventScopingError."""
        hardware = obj.event_destiny_hardware.all_events().all()
        return EventDestinyHardwareSerializer(hardware, many=True).data

    class Meta:
        model = Team
        fields = [
            'id', 'number', 'name', 'attendees', 'table', 'hardware_hack',
            'startup_hack', 'community_hack', 'project', 'lighthouse',
            'tracks', 'destiny_hardware', 'event_tracks', 'event_destiny_hardware',
            'team_description', 'created_at', 'updated_at'
        ]


class TeamCreateSerializer(EventScopedSerializer):
    class Meta:
        model = Team
        fields = ['id', 'name', 'attendees', 'table', 'team_description', 'community_hack']


class TeamUpdateSerializer(EventScopedSerializer):
    table = TableSerializer(allow_null=True)
    project = ProjectSerializer()
    tracks = fields.MultipleChoiceField(choices=Track.choices)
    destiny_hardware = fields.MultipleChoiceField(choices=DestinyHardware.choices)
    # Write-only fields for accepting UUIDs - read handled in to_representation
    event_tracks = serializers.PrimaryKeyRelatedField(
        queryset=EventTrack.objects.all_events(),
        many=True,
        required=False,
        write_only=True
    )
    event_destiny_hardware = serializers.PrimaryKeyRelatedField(
        queryset=EventDestinyHardware.objects.all_events(),
        many=True,
        required=False,
        write_only=True
    )

    class Meta:
        model = Team
        fields = [
            'id', 'name', 'attendees', 'table', 'team_description',
            'tracks', 'destiny_hardware', 'event_tracks', 'event_destiny_hardware',
            'project', 'hardware_hack', 'startup_hack', 'community_hack'
        ]

    def to_representation(self, instance):
        """Override to handle event-scoped M2M fields with proper scoping."""
        ret = super().to_representation(instance)
        # Add event_tracks with properly scoped query
        ret['event_tracks'] = [
            str(track.id) for track in instance.event_tracks.all_events().all()
        ]
        # Add event_destiny_hardware with properly scoped query
        ret['event_destiny_hardware'] = [
            str(hw.id) for hw in instance.event_destiny_hardware.all_events().all()
        ]
        return ret

    def validate(self, attrs):
        attrs = super().validate(attrs)
        event = self.instance.event if self.instance else event_context.get_current_event()
        if event:
            errors = {}
            limits = [
                ('event_tracks', event.max_team_tracks, 'track'),
                ('event_destiny_hardware', event.max_team_technology_tracks, 'technology track'),
            ]
            for field, limit, noun in limits:
                selected = attrs.get(field)
                if selected is not None and len(selected) > limit:
                    errors[field] = f"Select up to {limit} {noun}{'' if limit == 1 else 's'}."
            if errors:
                raise serializers.ValidationError(errors)
        return attrs

    def update(self, instance, validated_data):
        """Override update to handle event-scoped ManyToMany fields."""
        # Extract M2M fields to handle separately (avoid EventScopingError)
        event_tracks_data = validated_data.pop('event_tracks', None)
        event_destiny_hardware_data = validated_data.pop('event_destiny_hardware', None)

        # Update instance with remaining validated data
        instance = super().update(instance, validated_data)

        # Handle event_tracks M2M - use clear() + add() to avoid scoping issues
        if event_tracks_data is not None:
            instance.event_tracks.clear()
            instance.event_tracks.add(*event_tracks_data)

        # Handle event_destiny_hardware M2M - use clear() + add() to avoid scoping issues
        if event_destiny_hardware_data is not None:
            instance.event_destiny_hardware.clear()
            instance.event_destiny_hardware.add(*event_destiny_hardware_data)

        return instance


class TableDetailSerializer(EventScopedSerializer):
    team = TeamSerializer()
    lighthouse = TeamLightHouseSerializer()
    location = LocationSerializer()

    class Meta:
        model = Table
        fields = ['id', 'number', 'location', 'team', 'lighthouse',
                  'created_at', 'updated_at']


class TableCreateSerializer(EventScopedSerializer):
    class Meta:
        model = Table
        fields = ['id', 'number', 'location']


class MentorRequestSerializer(serializers.Serializer):
    table = serializers.IntegerField()


class LightHousesSerializer(EventScopedSerializer):
    class Meta:
        model = LightHouse
        fields = ['id', 'table', 'ip_address', 'announcement_pending',
                  'mentor_requested', 'auxiliary_requested',
                  'created_at', 'updated_at']


class HardwareCountSerializer(serializers.ModelSerializer):
    available = serializers.IntegerField()
    checked_out = serializers.IntegerField()
    total = serializers.IntegerField()
    image = FileUploadSerializer()
    tags = fields.MultipleChoiceField(choices=HardwareTags)
    relates_to_event_destiny_hardware = serializers.SerializerMethodField()

    def get_relates_to_event_destiny_hardware(self, obj):
        """Scoped M2M read for list (same pattern as HardwareSerializer)."""
        return [
            str(hw.id)
            for hw in obj.relates_to_event_destiny_hardware.all_events().all()
        ]

    class Meta:
        model = Hardware
        fields = ['id', 'name', 'description', 'image', 'sponsor_company',
                  'relates_to_destiny_hardware', 'relates_to_event_destiny_hardware',
                  'available', 'checked_out', 'total',
                  'created_at', 'updated_at', 'tags']


class HardwareDeviceHardwareCountDetailSerializer(serializers.ModelSerializer):
    class Meta:
        model = HardwareDevice
        fields = ['id', 'serial', 'checked_out_to',
                  'created_at', 'updated_at']


class HardwareCountDetailSerializer(serializers.ModelSerializer):
    available = serializers.IntegerField()
    checked_out = serializers.IntegerField()
    total = serializers.IntegerField()
    hardware_devices = HardwareDeviceHardwareCountDetailSerializer(many=True)
    image = FileUploadSerializer()
    tags = fields.MultipleChoiceField(choices=HardwareTags)
    relates_to_event_destiny_hardware = serializers.SerializerMethodField()

    def get_relates_to_event_destiny_hardware(self, obj):
        """Scoped M2M read for detail (same pattern as HardwareSerializer)."""
        return [
            str(hw.id)
            for hw in obj.relates_to_event_destiny_hardware.all_events().all()
        ]

    class Meta:
        model = Hardware
        fields = ['id', 'name', 'description', 'image',
                  'relates_to_destiny_hardware', 'relates_to_event_destiny_hardware',
                  'available', 'checked_out', 'total',
                  'created_at', 'updated_at', 'hardware_devices', 'tags']


class HardwareSerializer(EventScopedSerializer):
    image = FileUploadSerializer()
    tags = fields.MultipleChoiceField(choices=HardwareTags)
    relates_to_event_destiny_hardware = serializers.SerializerMethodField()

    def get_relates_to_event_destiny_hardware(self, obj):
        """Properly scope EventDestinyHardware query to avoid EventScopingError."""
        hardware = obj.relates_to_event_destiny_hardware.all_events().all()
        return EventDestinyHardwareSerializer(hardware, many=True).data

    class Meta:
        model = Hardware
        fields = ['id', 'name', 'description', 'image', 'tags', 'sponsor_company',
                  'relates_to_destiny_hardware', 'relates_to_event_destiny_hardware',
                  'created_at', 'updated_at']


class HardwareCreateSerializer(EventScopedSerializer):
    tags = fields.MultipleChoiceField(choices=HardwareTags)
    # Write-only: read handled in to_representation (avoids PrimaryKeyRelatedField
    # iterating an unscoped EventDestinyHardware M2M on create/update response).
    relates_to_event_destiny_hardware = serializers.PrimaryKeyRelatedField(
        queryset=EventDestinyHardware.objects.all_events(),
        many=True,
        required=False,
        write_only=True,
    )

    class Meta:
        model = Hardware
        fields = ['id', 'name', 'description', 'image', 'tags', 'sponsor_company',
                  'relates_to_destiny_hardware', 'relates_to_event_destiny_hardware']

    def to_representation(self, instance):
        """Add relates_to_event_destiny_hardware with a properly scoped M2M read."""
        ret = super().to_representation(instance)
        ret['relates_to_event_destiny_hardware'] = [
            str(hw.id)
            for hw in instance.relates_to_event_destiny_hardware.all_events().all()
        ]
        return ret

    def _set_relates_to_event_destiny_hardware(self, instance, items):
        # clear()+add() avoids Django M2M set()'s old_ids scan on an unscoped
        # EventScopedQuerySet (same pattern as TeamUpdateSerializer).
        instance.relates_to_event_destiny_hardware.clear()
        if items:
            instance.relates_to_event_destiny_hardware.add(*items)

    def create(self, validated_data):
        destiny_hardware = validated_data.pop('relates_to_event_destiny_hardware', None)
        instance = super().create(validated_data)
        if destiny_hardware is not None:
            self._set_relates_to_event_destiny_hardware(instance, destiny_hardware)
        return instance

    def update(self, instance, validated_data):
        destiny_hardware = validated_data.pop('relates_to_event_destiny_hardware', None)
        instance = super().update(instance, validated_data)
        if destiny_hardware is not None:
            self._set_relates_to_event_destiny_hardware(instance, destiny_hardware)
        return instance


class HardwareDeviceHardwareSerializer(serializers.ModelSerializer):
    class Meta:
        model = Hardware
        fields = ['id', 'name', 'tags', 'sponsor_company']


class HardwareDeviceSerializer(EventScopedSerializer):
    class Meta:
        model = HardwareDevice
        fields = ['id', 'hardware', 'serial', 'checked_out_to',
                  'created_at', 'updated_at']


class HardwareDeviceHistorySerializer(serializers.ModelSerializer):
    class Meta:
        model = HardwareDevice.history.model
        fields = ['history_id', 'id', 'hardware', 'serial', 'checked_out_to',
                  'created_at', 'updated_at', 'history_type']


class HardwareRequestSerializer(EventScopedSerializer):
    class Meta:
        model = HardwareRequest
        fields = ["id", "hardware", "hardware_device", "requester", "team", "reason", "status", "created_at", "updated_at"]


class HardwareRequestRequesterSerializer(serializers.ModelSerializer):
    class Meta:
        model = Attendee
        fields = ["id", "first_name", "last_name"]


class HardwareRequestListSerializer(serializers.ModelSerializer):
    requester = HardwareRequestRequesterSerializer()
    team = TeamSerializer()

    class Meta:
        model = HardwareRequest
        fields = ["id", "hardware", "hardware_device", "requester", "team", "reason", "status", "created_at", "updated_at"]


class HardwareDeviceDetailSerializer(serializers.ModelSerializer):
    hardware = HardwareDeviceHardwareSerializer(read_only=True)
    checked_out_to = HardwareRequestSerializer(read_only=True)

    class Meta:
        model = HardwareDevice
        fields = ['id', 'hardware', 'serial', 'checked_out_to',
                  'created_at', 'updated_at']


class HardwareRequestDetailSerializer(serializers.ModelSerializer):
    hardware = HardwareCountSerializer(read_only=True)
    hardware_device = HardwareDeviceDetailSerializer(read_only=True)
    requester = AttendeeSerializer(read_only=True)
    team = TeamSerializer()

    class Meta:
        model = HardwareRequest
        fields = ["id", "hardware", "hardware_device", "requester", "team", "reason", "status", "created_at", "updated_at"]


class HardwareRequestCreateSerializer(EventScopedSerializer):
    hardware = serializers.PrimaryKeyRelatedField(queryset=Hardware.objects.all())
    requester = serializers.SlugRelatedField(
        slug_field="email",
        queryset=Attendee.objects.all()
    )

    class Meta:
        model = HardwareRequest
        fields = ["id", "hardware", "hardware_device", "requester", "team", "reason", "status", "created_at", "updated_at"]


class WorkshopSerializer(EventScopedSerializer):
    recommended_for = fields.MultipleChoiceField(choices=ParticipationRole.choices)

    skills = serializers.SerializerMethodField()
    hardware = serializers.SerializerMethodField()

    class Meta:
        model = Workshop
        fields = "__all__"

    @extend_schema_field(serializers.ListField(child=serializers.IntegerField()))
    def get_skills(self, obj):
        """Get skill IDs from the workshop's existing relationships."""
        return list(Skill.objects.for_event(obj.event).filter(workshop_skills=obj).values_list('id', flat=True))

    @extend_schema_field(serializers.ListField(child=serializers.IntegerField()))
    def get_hardware(self, obj):
        """Get hardware IDs from the workshop's existing relationships."""
        return list(Hardware.objects.for_event(obj.event).filter(workshop_hardware=obj).values_list('id', flat=True))


class WorkshopAttendeeSerializer(EventScopedSerializer):
    class Meta:
        model = WorkshopAttendee
        fields = "__all__"


class WorkshopAttendeeWorkshopDetailSerializer(serializers.ModelSerializer):
    workshop = WorkshopSerializer()

    class Meta:
        model = WorkshopAttendee
        fields = ['id', 'workshop', 'participation', 'created_at', 'updated_at']


class AttendeeDetailSerializer(serializers.ModelSerializer):
    skill_proficiencies = SkillProficiencyAttendeeSerializer(many=True)
    profile_image = FileUploadSerializer()
    team = TeamSerializer()
    event_rsvp = EventRsvpSummarySerializer()
    hardware_devices = HardwareDeviceDetailSerializer(many=True)
    workshops = WorkshopAttendeeWorkshopDetailSerializer(many=True)
    intended_tracks = fields.MultipleChoiceField(choices=Track.choices)
    prefers_destiny_hardware = fields.MultipleChoiceField(
        choices=DestinyHardware.choices
    )
    intended_event_tracks = EventTrackSerializer(
        many=True, read_only=True, source='_cached_intended_event_tracks'
    )
    prefers_event_destiny_hardware = EventDestinyHardwareSerializer(
        many=True, read_only=True, source='_cached_prefers_event_destiny_hardware'
    )

    class Meta:
        model = Attendee
        fields = ['id', 'first_name', 'last_name', 'skill_proficiencies',
                  'profile_image', 'bio', 'checked_in_at', 'team', 'event_rsvp',
                  'hardware_devices', 'communications_platform_username', 'email',
                  'workshops', 'participation_class',
                  'initial_setup', 'prefers_destiny_hardware', 'guardian_of',
                  'sponsor_handler', 'intended_tracks', 'intended_hardware_hack',
                  'intended_event_tracks', 'prefers_event_destiny_hardware',
                  'created_at', 'updated_at']


class AttendeePatchSerializer(serializers.ModelSerializer):
    intended_tracks = fields.MultipleChoiceField(choices=Track.choices)
    prefers_destiny_hardware = fields.MultipleChoiceField(
        choices=DestinyHardware.choices
    )
    # Use SerializerMethodField to properly scope event-scoped ManyToMany queries
    intended_event_tracks = serializers.SerializerMethodField()
    prefers_event_destiny_hardware = serializers.SerializerMethodField()

    def get_intended_event_tracks(self, obj: Attendee) -> list[int]:
        """Return IDs of intended event tracks with proper event scoping."""
        return list(obj.intended_event_tracks.all_events().values_list('id', flat=True))

    def get_prefers_event_destiny_hardware(self, obj: Attendee) -> list[int]:
        """Return IDs of preferred event destiny hardware with proper event scoping."""
        return list(
            obj.prefers_event_destiny_hardware.all_events().values_list('id', flat=True)
        )

    class Meta:
        model = Attendee
        fields = ['id', 'first_name', 'last_name', 'authentication_id',
                  'profile_image', 'bio', 'checked_in_at', 'prefers_destiny_hardware',
                  'communications_platform_username', 'email',
                  'prefers_destiny_hardware', 'intended_hardware_hack',
                  'participation_class', 'initial_setup',
                  'guardian_of', 'sponsor_handler', 'intended_tracks',
                  'intended_event_tracks', 'prefers_event_destiny_hardware',
                  'created_at', 'updated_at']


class AttendeeUpdateSerializer(serializers.ModelSerializer):
    intended_tracks = fields.MultipleChoiceField(choices=Track.choices)
    prefers_destiny_hardware = fields.MultipleChoiceField(
        choices=DestinyHardware.choices
    )
    # Use SerializerMethodField to properly scope event-scoped ManyToMany queries
    intended_event_tracks = serializers.SerializerMethodField()
    prefers_event_destiny_hardware = serializers.SerializerMethodField()

    def get_intended_event_tracks(self, obj: Attendee) -> list[int]:
        """Return IDs of intended event tracks with proper event scoping."""
        return list(obj.intended_event_tracks.all_events().values_list('id', flat=True))

    def get_prefers_event_destiny_hardware(self, obj: Attendee) -> list[int]:
        """Return IDs of preferred event destiny hardware with proper event scoping."""
        return list(obj.prefers_event_destiny_hardware.all_events().values_list(
            'id', flat=True)
        )

    class Meta:
        model = Attendee
        fields = ['id', 'first_name', 'last_name',
                  'profile_image', 'bio', 'checked_in_at', 'prefers_destiny_hardware',
                  'communications_platform_username', 'email',
                  'prefers_destiny_hardware',
                  'participation_class', 'initial_setup',
                  'guardian_of', 'sponsor_handler', 'intended_tracks',
                  'intended_hardware_hack',
                  'intended_event_tracks', 'prefers_event_destiny_hardware',
                  'created_at', 'updated_at', 'authentication_id']


class AttendeePreferenceSerializer(EventScopedSerializer):

    class Meta:
        model = AttendeePreference
        fields = "__all__"


class DestinyTeamSerializer(EventScopedSerializer):
    attendees = AttendeeNameSerializer(many=True)
    table = TableNumberSerializer()

    class Meta:
        model = DestinyTeam
        fields = "__all__"


class DestinyTeamUpdateSerializer(EventScopedSerializer):
    table = TableNumberSerializer()

    class Meta:
        model = DestinyTeam
        fields = "__all__"


class DestinyTeamAttendeeVibeSerializer(EventScopedSerializer):

    class Meta:
        model = DestinyTeamAttendeeVibe
        fields = "__all__"


class SponsorSerializer(EventScopedSerializer):
    class Meta:
        model = Sponsor
        fields = "__all__"


class SponsorEventEngagementSerializer(EventScopedSerializer):
    class Meta:
        model = SponsorEventEngagement
        fields = "__all__"


class QueueRsvpEmailsSerializer(serializers.Serializer):
    application_ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
    )
    resend = serializers.BooleanField(default=False)


# --- Gavel sync (shapes of Gavel's responses, see gavel/schemas.py) ---
#
# These describe what Gavel returns, for the OpenAPI schema and so the backend
# can check Gavel's responses before passing them on. Fields Gavel adds that
# aren't listed here are passed through unchecked.

class GavelRecordCountsSerializer(serializers.Serializer):
    """What one sync did to an event's projects or judges."""
    created = serializers.IntegerField()
    updated = serializers.IntegerField()
    unchanged = serializers.IntegerField()
    deactivated = serializers.IntegerField()
    deactivation_blocked = serializers.IntegerField(
        help_text="No longer sent, but left active because judging has started",
    )
    locked = serializers.IntegerField(help_text="Edited by hand in Gavel, so left alone by syncs")


class GavelRecordTotalsSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    active = serializers.IntegerField()
    locked = serializers.IntegerField()


class GavelInviteCountsSerializer(serializers.Serializer):
    """Active judges in each invite state."""
    unknown = serializers.IntegerField(
        help_text="Judges from before invites were tracked; may or may not have been sent one",
    )
    pending = serializers.IntegerField()
    queued = serializers.IntegerField()
    sent = serializers.IntegerField()
    failed = serializers.IntegerField()


class GavelEmailWorkerSerializer(serializers.Serializer):
    """Gavel's Celery worker that sends emails. Null values couldn't be checked."""
    up = serializers.BooleanField(allow_null=True)
    queued = serializers.IntegerField(
        allow_null=True,
        help_text="Send tasks waiting; each is a batch of one or more emails",
    )


class GavelEventSummarySerializer(serializers.Serializer):
    """What Gavel holds for an event."""
    external_id = serializers.CharField(help_text="The RH.world event ID")
    name = serializers.CharField()
    last_synced = serializers.DateTimeField(allow_null=True)
    judging_started = serializers.BooleanField(
        help_text="Judging has been opened or a judge has voted, so syncs no longer "
        "deactivate anything",
    )
    closed = serializers.BooleanField(help_text="Judging is closed (new events start closed)")
    archived = serializers.BooleanField(help_text="Login links no longer work")
    projects = GavelRecordTotalsSerializer()
    judges = GavelRecordTotalsSerializer()
    invites = GavelInviteCountsSerializer()
    email_worker = GavelEmailWorkerSerializer(
        allow_null=True, required=False,
        help_text="Only in the status response. Null if Gavel doesn't send email through "
        "its worker (SendGrid, or email disabled)",
    )


class GavelSkippedProjectSerializer(serializers.Serializer):
    external_id = serializers.CharField()
    name = serializers.CharField(allow_null=True)
    reason = serializers.CharField(help_text='e.g. "no table assigned", "no team", "community hack"')


class GavelFieldChangeSerializer(serializers.Serializer):
    """A field's value in Gavel ("from") and the value the sync sends ("to")."""
    to = serializers.CharField(allow_blank=True)

    def get_fields(self):
        # "from" is a Python keyword, so it can't be declared as an attribute
        fields = super().get_fields()
        fields["from"] = serializers.CharField(allow_null=True, allow_blank=True)
        return fields


GAVEL_RECORD_ACTIONS = [
    "created", "updated", "reactivated", "unchanged", "locked", "deactivated",
    "deactivation_blocked",
]


GAVEL_INVITE_STATUSES = [
    ("unknown", "From before invites were tracked"),
    ("pending", "Not sent yet"),
    ("queued", "Waiting for Gavel's email worker"),
    ("sent", "Sent"),
    ("failed", "Failed, see invite_error"),
]


GAVEL_INVITE_ONLY_CHOICES = [("unsent", "Every active judge whose invite is pending or failed")]


class GavelInviteStateSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=GAVEL_INVITE_STATUSES)
    sent_at = serializers.DateTimeField(allow_null=True)
    error = serializers.CharField(allow_null=True)


class GavelRecordChangeSerializer(serializers.Serializer):
    """What a sync did, or would do, to one record in Gavel."""
    external_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    action = serializers.ChoiceField(choices=GAVEL_RECORD_ACTIONS)
    changes = serializers.DictField(
        child=GavelFieldChangeSerializer(),
        help_text="Fields that differ. For locked records, what the sync would have changed",
    )
    missing = serializers.BooleanField(help_text="In Gavel but not sent by RH.world")
    will_invite = serializers.BooleanField(help_text="Judges only: will be sent an invite")
    invite = GavelInviteStateSerializer(
        allow_null=True, help_text="Judges only: their invite, as the sync leaves it",
    )


class GavelSyncChangesSerializer(serializers.Serializer):
    projects = GavelRecordChangeSerializer(many=True, required=False)
    judges = GavelRecordChangeSerializer(many=True, required=False)


GAVEL_RECORD_STATUSES = [
    ("new", "Not in Gavel yet"),
    ("changed", "In Gavel but out of date, or coming back after being removed"),
    ("synced", "In Gavel and up to date"),
    ("locked", "Edited in Gavel, so syncs leave it alone"),
    ("removed", "In Gavel but no longer sent, so it's deactivated"),
    (
        "deactivation_blocked",
        "In Gavel but no longer sent, and left active because judging has started",
    ),
    ("skipped", "Not sent to Gavel, see skipped_reason"),
]


class GavelProjectRecordSerializer(serializers.Serializer):
    external_id = serializers.CharField(help_text="The project ID sent to Gavel")
    project_id = serializers.UUIDField(
        allow_null=True, help_text="Null if the project no longer exists in RH.world",
    )
    name = serializers.CharField(allow_null=True)
    team_id = serializers.UUIDField(allow_null=True)
    team_name = serializers.CharField(allow_null=True)
    location = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(choices=GAVEL_RECORD_STATUSES)
    changes = serializers.DictField(child=GavelFieldChangeSerializer())
    missing = serializers.BooleanField(help_text="In Gavel but not sent this time")
    skipped_reason = serializers.CharField(allow_null=True)


class GavelJudgeRecordSerializer(serializers.Serializer):
    external_id = serializers.CharField(help_text="The attendee ID sent to Gavel")
    attendee_id = serializers.UUIDField(
        allow_null=True, help_text="Null if the attendee no longer exists in RH.world",
    )
    name = serializers.CharField(allow_null=True)
    email = serializers.CharField(allow_null=True)
    sponsor_company = serializers.CharField(allow_null=True)
    status = serializers.ChoiceField(
        choices=[s for s in GAVEL_RECORD_STATUSES if s[0] != "skipped"],
    )
    changes = serializers.DictField(child=GavelFieldChangeSerializer())
    missing = serializers.BooleanField(help_text="In Gavel but not sent this time")
    invite_status = serializers.ChoiceField(choices=GAVEL_INVITE_STATUSES)
    invite_sent_at = serializers.DateTimeField(allow_null=True)
    invite_error = serializers.CharField(allow_null=True)


class GavelSyncRecordsSerializer(serializers.Serializer):
    projects = GavelProjectRecordSerializer(many=True)
    judges = GavelJudgeRecordSerializer(many=True)


class GavelSyncResultSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField(help_text="True if nothing was saved")
    event = GavelEventSummarySerializer()
    projects = GavelRecordCountsSerializer(required=False)
    judges = GavelRecordCountsSerializer(required=False)
    changes = GavelSyncChangesSerializer(
        required=False, help_text="From Gavel: what happened to each record",
    )
    invites_queued = serializers.IntegerField(
        required=False, help_text="Invites handed to Gavel's email worker",
    )
    invite_error = serializers.CharField(required=False)
    skipped_projects = GavelSkippedProjectSerializer(
        many=True, help_text="Added by RH.world: projects that weren't sent to Gavel, and why",
    )
    records = GavelSyncRecordsSerializer(
        required=False,
        help_text="Added by RH.world: every project and judge with its sync status. "
        "Missing if Gavel doesn't report changes",
    )


class GavelKindCountsSerializer(serializers.Serializer):
    projects = serializers.IntegerField()
    judges = serializers.IntegerField()


class GavelClearResultSerializer(serializers.Serializer):
    event = GavelEventSummarySerializer()
    deleted = GavelKindCountsSerializer()
    deactivated = GavelKindCountsSerializer(help_text="Kept but disabled because they have votes")


class GavelDeactivationSerializer(serializers.Serializer):
    external_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)


class GavelDeactivationsSerializer(serializers.Serializer):
    projects = GavelDeactivationSerializer(many=True, required=False)
    judges = GavelDeactivationSerializer(many=True, required=False)


class GavelErrorSerializer(serializers.Serializer):
    error = serializers.CharField()
    code = serializers.CharField(
        required=False,
        help_text='From Gavel, e.g. "validation_error", "not_found", '
        '"deactivation_confirmation_required"',
    )
    details = serializers.JSONField(required=False, help_text="From Gavel, e.g. per-field problems")
    limit = serializers.IntegerField(
        required=False,
        help_text="With deactivation_confirmation_required: deactivations allowed without approval",
    )
    deactivations = GavelDeactivationsSerializer(
        required=False,
        help_text="With deactivation_confirmation_required: every record the sync would "
        "deactivate. Approve them in allow_deactivate and retry",
    )


@extend_schema_field(PolymorphicProxySerializer(
    component_name="GavelSyncLogResult",
    serializers=[GavelSyncResultSerializer, GavelClearResultSerializer],
    resource_type_field_name=None,
))
class GavelSyncLogResultField(serializers.JSONField):
    """A stored sync or clear result, typed in the schema as either one."""


class GavelSyncLogSerializer(serializers.ModelSerializer):
    triggered_by = serializers.SerializerMethodField()
    result = GavelSyncLogResultField(read_only=True, allow_null=True)

    class Meta:
        model = models.GavelSyncLog
        fields = ["id", "created_at", "triggered_by", "action", "status", "error", "result"]
        read_only_fields = fields

    def get_triggered_by(self, obj) -> str | None:
        attendee = obj.triggered_by
        if attendee is None:
            return None
        return f"{attendee.first_name} {attendee.last_name}".strip() or attendee.email


class GavelAllowDeactivateSerializer(serializers.Serializer):
    projects = serializers.ListField(
        child=serializers.CharField(max_length=64), default=list,
        help_text="external_ids of projects approved for deactivation",
    )
    judges = serializers.ListField(
        child=serializers.CharField(max_length=64), default=list,
        help_text="external_ids of judges approved for deactivation",
    )


class GavelSyncRequestSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField(default=False)
    send_invites = serializers.BooleanField(default=False)
    allow_deactivate = GavelAllowDeactivateSerializer(
        required=False,
        help_text="Needed when a sync would deactivate more than Gavel's limit "
        "(sync_max_deactivations): every record it deactivates must be listed",
    )


class GavelInviteRequestSerializer(serializers.Serializer):
    """Either specific judges (attendee IDs), or {"only": "unsent"}."""
    external_ids = serializers.ListField(
        child=serializers.CharField(max_length=64), required=False,
        help_text="Judges to email, even if they were already sent a link",
    )
    only = serializers.ChoiceField(choices=GAVEL_INVITE_ONLY_CHOICES, required=False)

    def validate(self, attrs):
        if ("external_ids" in attrs) == ("only" in attrs):
            raise serializers.ValidationError('Give exactly one of "external_ids" or "only".')
        return attrs


class GavelInvitedJudgeSerializer(serializers.Serializer):
    external_id = serializers.CharField()
    name = serializers.CharField()
    email = serializers.CharField()


class GavelSkippedInviteSerializer(serializers.Serializer):
    external_id = serializers.CharField()
    reason = serializers.CharField(help_text='e.g. "not found", "inactive"')


class GavelInviteResultSerializer(serializers.Serializer):
    queued = GavelInvitedJudgeSerializer(many=True)
    skipped = GavelSkippedInviteSerializer(many=True)
    invite_error = serializers.CharField(
        allow_null=True, help_text="Set if the invites couldn't be queued",
    )
    event = GavelEventSummarySerializer()


class GavelEventStateRequestSerializer(serializers.Serializer):
    """
    {"closed": false} opens judging and {"closed": true} closes it.
    {"archived": true} archives the event: judging closes and login links stop
    working. {"archived": false} unarchives it, leaving judging closed.
    """
    closed = serializers.BooleanField(required=False)
    archived = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError('Give "closed", "archived" or both.')
        if attrs.get("archived") and attrs.get("closed") is False:
            raise serializers.ValidationError("An archived event can't be open.")
        return attrs


class GavelSyncStatusSerializer(serializers.Serializer):
    gavel = GavelEventSummarySerializer(
        allow_null=True, help_text="Null if the event has never been synced to Gavel",
    )
    gavel_admin_url = serializers.CharField(
        allow_null=True, help_text="Gavel's admin page, or null if GAVEL_PUBLIC_URL isn't set",
    )
    history = GavelSyncLogSerializer(many=True)


# --- Application weekly stats (response shapes for the OpenAPI schema) ---

class ApplicationStatsGroupValueSerializer(serializers.Serializer):
    key = serializers.CharField()
    count = serializers.FloatField(allow_null=True)
    cumulative = serializers.FloatField(allow_null=True)


class ApplicationStatsSeriesSerializer(serializers.Serializer):
    event_id = serializers.UUIDField()
    iso_week = serializers.CharField(allow_null=True)
    count = serializers.IntegerField(allow_null=True)
    cumulative = serializers.IntegerField(allow_null=True)
    partial = serializers.BooleanField()
    groups = ApplicationStatsGroupValueSerializer(many=True)


class ApplicationStatsAverageSerializer(serializers.Serializer):
    count = serializers.FloatField(allow_null=True)
    cumulative = serializers.FloatField(allow_null=True)
    groups = ApplicationStatsGroupValueSerializer(many=True)


class ApplicationStatsRowSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    excluded = serializers.BooleanField()
    partial = serializers.BooleanField()
    series = ApplicationStatsSeriesSerializer(many=True)
    average = ApplicationStatsAverageSerializer(allow_null=True)
    diff_percent = serializers.FloatField(allow_null=True)


class ApplicationStatsEventSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    role = serializers.ChoiceField(choices=['focus', 'comparison'])
    start_date = serializers.DateTimeField()
    applications_open_at = serializers.DateTimeField(allow_null=True)
    applications_close_at = serializers.DateTimeField(allow_null=True)
    open_inferred = serializers.BooleanField()
    close_inferred = serializers.BooleanField()


class ApplicationStatsGroupSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()


class ApplicationStatsSummarySerializer(serializers.Serializer):
    week_key = serializers.CharField(allow_null=True)
    week_label = serializers.CharField(allow_null=True)
    partial = serializers.BooleanField(help_text='True when the summary week is still in progress.')
    focus_cumulative = serializers.IntegerField(allow_null=True)
    average_cumulative = serializers.FloatField(allow_null=True)
    diff_percent = serializers.FloatField(allow_null=True)


class ApplicationWeeklyStatsSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=['calendar', 'relative'])
    group_by = serializers.ChoiceField(choices=['none', 'participation_class'])
    participation_classes = serializers.ListField(child=serializers.CharField())
    focus_event_id = serializers.UUIDField()
    events = ApplicationStatsEventSerializer(many=True)
    groups = ApplicationStatsGroupSerializer(many=True)
    rows = ApplicationStatsRowSerializer(many=True)
    summary = ApplicationStatsSummarySerializer()


# --- Team-formation directory -------------------------------------------------
# EventRsvp stores the profile settings as JSON. These serializers are the only
# way in or out, so the OpenAPI schema (and the orval-generated frontend types)
# get a real shape instead of an untyped object.

class ProfileOverridesSerializer(serializers.Serializer):
    """One optional value per overridable field. Keep in sync with
    team_directory.OVERRIDABLE_FIELDS (enforced by a test)."""
    bio = serializers.CharField(max_length=1000, required=False, allow_null=True, allow_blank=True)
    email = serializers.EmailField(required=False, allow_null=True, allow_blank=True)
    discord = serializers.CharField(max_length=40, required=False, allow_null=True, allow_blank=True)
    portfolio = serializers.URLField(max_length=500, required=False, allow_null=True, allow_blank=True)
    secondary_portfolio = serializers.URLField(
        max_length=500, required=False, allow_null=True, allow_blank=True
    )

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = set(data) - set(self.fields)
            if unknown:
                raise serializers.ValidationError(
                    {key: 'Not an overridable field.' for key in sorted(unknown)}
                )
        return super().to_internal_value(data)


class ProfileSourceValuesSerializer(serializers.Serializer):
    """What each overridable field shows when there is no override."""
    bio = serializers.CharField(allow_null=True)
    email = serializers.CharField(allow_null=True)
    discord = serializers.CharField(allow_null=True)
    portfolio = serializers.CharField(allow_null=True)
    secondary_portfolio = serializers.CharField(allow_null=True)


class ProfileCardSerializer(serializers.Serializer):
    """What one attendee sees of another. Hidden fields are null."""
    attendee_id = serializers.UUIDField()
    first_name = serializers.CharField()
    last_name = serializers.CharField()
    participation_class = serializers.ChoiceField(choices=models.ParticipationClass.choices)
    directory_listed = serializers.BooleanField()
    participation_role = serializers.ChoiceField(
        choices=ParticipationRole.choices, allow_null=True
    )
    looking_for_team = serializers.BooleanField(
        allow_null=True, help_text='Participants only: true when they have no team yet.'
    )
    team_name = serializers.CharField(allow_null=True)
    photo_url = serializers.CharField(allow_null=True)
    bio = serializers.CharField(allow_null=True)
    email = serializers.CharField(allow_null=True)
    discord = serializers.CharField(allow_null=True)
    portfolio = serializers.CharField(allow_null=True)
    secondary_portfolio = serializers.CharField(allow_null=True)


class DirectoryCardSerializer(ProfileCardSerializer):
    """A card as seen when browsing or scanning, plus whether it's already in
    the requester's contacts."""
    connected = serializers.BooleanField(
        help_text="True when this person is already in the requester's contacts."
    )


class TeamFormationProfileSerializer(serializers.Serializer):
    """The requesting attendee's own directory settings."""
    directory_listed = serializers.BooleanField(
        allow_null=True,
        help_text='null until the attendee chooses; it cannot be reset to null.',
    )
    visible_fields = serializers.ListField(
        child=serializers.ChoiceField(choices=models.ShareableProfileField.choices),
        source='profile_visible_fields',
    )
    overrides = ProfileOverridesSerializer(source='profile_overrides')
    source_values = ProfileSourceValuesSerializer(read_only=True)
    full_card = ProfileCardSerializer(
        read_only=True,
        help_text='Your card with every field shown, for previewing visibility choices.',
    )

    def validate_directory_listed(self, value):
        if value is None:
            raise serializers.ValidationError('Choose true or false.')
        return value

    def validate_visible_fields(self, value):
        # De-duplicate while keeping the attendee's order.
        return list(dict.fromkeys(value))

    def to_representation(self, rsvp):
        from infrastructure.services import team_directory
        return {
            'directory_listed': rsvp.directory_listed,
            'visible_fields': sorted(team_directory.visible_fields(rsvp)),
            'overrides': team_directory.clean_overrides(rsvp.profile_overrides),
            'source_values': {
                field.value: value
                for field, value in team_directory.source_values(rsvp).items()
            },
            'full_card': ProfileCardSerializer(team_directory.full_card(rsvp)).data,
        }

    def update(self, rsvp, validated_data):
        from infrastructure.services import team_directory
        if 'directory_listed' in validated_data:
            rsvp.directory_listed = validated_data['directory_listed']
        if 'profile_visible_fields' in validated_data:
            rsvp.profile_visible_fields = validated_data['profile_visible_fields']
        if 'profile_overrides' in validated_data:
            # The whole object is replaced; omitted/null fields use the source
            # value and "" means the attendee cleared it on purpose.
            rsvp.profile_overrides = team_directory.clean_overrides(
                validated_data['profile_overrides']
            )
        rsvp.save(update_fields=[
            'directory_listed', 'profile_visible_fields', 'profile_overrides', 'updated_at',
        ])
        return rsvp


class ConnectionSerializer(serializers.Serializer):
    """An entry in the requesting attendee's personal contacts."""
    id = serializers.UUIDField(read_only=True)
    note = serializers.CharField(max_length=500, allow_blank=True)
    created_at = serializers.DateTimeField(read_only=True, allow_null=True)
    person = ProfileCardSerializer(read_only=True)


class ConnectionCreateSerializer(serializers.Serializer):
    attendee = serializers.UUIDField(help_text='Attendee id, e.g. from a scanned badge QR code.')
    note = serializers.CharField(max_length=500, allow_blank=True, required=False, default='')


class ConnectionUpdateSerializer(serializers.Serializer):
    note = serializers.CharField(max_length=500, allow_blank=True)
