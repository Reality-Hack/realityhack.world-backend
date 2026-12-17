"""
Team-formation directory: what one attendee may see of another.

Each EventRsvp stores the attendee's choices in three columns:

- ``directory_listed``: None (not chosen yet), True or False.
- ``profile_visible_fields``: ShareableProfileField values to show.
- ``profile_overrides``: per-event replacements for source values.

Every card shows name and participation class. Listed participants also
always show role and looking-for-team, because the directory filters on them;
role is never shown for non-participants (mentors, judges, sponsors, ...). All
other fields appear only if the attendee made them visible. A card is the same
whether the viewer found the person in the directory, scanned their badge, or
has them in their contacts.
"""
import copy

from django.db.models import Exists, OuterRef, Q

from infrastructure.models import (
    EventRsvp, ParticipationClass, ShareableProfileField, Team,
)

# Fields an attendee can replace for this event. Photo is an upload and role
# drives the directory filter, so both always come from the source records.
OVERRIDABLE_FIELDS = (
    ShareableProfileField.BIO,
    ShareableProfileField.EMAIL,
    ShareableProfileField.DISCORD,
    ShareableProfileField.PORTFOLIO,
    ShareableProfileField.SECONDARY_PORTFOLIO,
)


def rsvps_for_cards(event):
    """EventRsvp queryset with what card building needs, annotated with
    ``has_team`` for this event."""
    teams = Team.objects.all_events().filter(
        event=event, attendees=OuterRef('attendee_id')
    )
    return (
        EventRsvp.objects.for_event(event)
        .select_related('attendee', 'attendee__profile_image', 'application')
        .annotate(has_team=Exists(teams))
    )


def filter_directory(queryset, participation_roles=None,
                     participation_classes=None, looking_for_team=None,
                     search=None):
    """Narrow a ``rsvps_for_cards`` queryset to the requested directory view."""
    queryset = queryset.filter(directory_listed=True)
    if participation_roles:
        # Roles only apply to participants (see build_card).
        queryset = queryset.filter(participation_class=ParticipationClass.PARTICIPANT)
        queryset = queryset.filter(
            Q(participation_role__in=participation_roles)
            | Q(participation_role__isnull=True,
                application__participation_role__in=participation_roles)
        )
    if participation_classes:
        queryset = queryset.filter(participation_class__in=participation_classes)
    if looking_for_team is not None:
        queryset = queryset.filter(participation_class=ParticipationClass.PARTICIPANT)
        queryset = queryset.filter(has_team=not looking_for_team)
    if search:
        for term in search.split():
            queryset = queryset.filter(
                Q(attendee__first_name__icontains=term)
                | Q(attendee__last_name__icontains=term)
            )
    return queryset.order_by('attendee__first_name', 'attendee__last_name')


def participation_role(rsvp):
    if rsvp.participation_role:
        return rsvp.participation_role
    if rsvp.application_id:
        return rsvp.application.participation_role
    return None


def source_values(rsvp):
    """The value each overridable field shows when there is no override."""
    attendee = rsvp.attendee
    application = rsvp.application if rsvp.application_id else None
    return {
        ShareableProfileField.BIO: attendee.bio or None,
        ShareableProfileField.EMAIL: attendee.email or None,
        ShareableProfileField.DISCORD: rsvp.communication_platform_username or None,
        ShareableProfileField.PORTFOLIO: application.portfolio if application else None,
        ShareableProfileField.SECONDARY_PORTFOLIO:
            application.secondary_portfolio if application else None,
    }


def clean_overrides(overrides):
    """Keep only known fields. A missing key (or None) means 'use the source
    value'; an empty string means the attendee cleared it on purpose."""
    return {
        key: value for key, value in (overrides or {}).items()
        if key in OVERRIDABLE_FIELDS and value is not None
    }


def effective_values(rsvp):
    values = source_values(rsvp)
    for key, value in clean_overrides(rsvp.profile_overrides).items():
        values[ShareableProfileField(key)] = value or None
    return values


def visible_fields(rsvp):
    return {f for f in (rsvp.profile_visible_fields or []) if f in ShareableProfileField.values}


def photo_url(attendee):
    image = attendee.profile_image
    if image is None or not image.file:
        return None
    return image.file.url


def build_card(rsvp, team_name=None):
    """Card data for ``ProfileCardSerializer``.

    ``rsvp`` must come from ``rsvps_for_cards``; pass ``team_name`` when you
    need it shown for listed participants.
    """
    attendee = rsvp.attendee
    shown = visible_fields(rsvp)
    values = effective_values(rsvp)
    listed = rsvp.directory_listed is True
    is_participant = rsvp.participation_class == ParticipationClass.PARTICIPANT

    def visible(field):
        return values.get(field) if field in shown else None

    card = {
        'attendee_id': attendee.id,
        'first_name': attendee.first_name,
        'last_name': attendee.last_name,
        'participation_class': rsvp.participation_class,
        'directory_listed': listed,
        # Roles (designer, developer, ...) describe hackers. Mentors, judges,
        # etc. often carry a default or leftover value, so never show it.
        'participation_role': (
            participation_role(rsvp)
            if is_participant and (listed or ShareableProfileField.ROLE in shown) else None
        ),
        'looking_for_team': (not rsvp.has_team) if listed and is_participant else None,
        'team_name': team_name if listed and is_participant else None,
        'photo_url': photo_url(attendee) if ShareableProfileField.PHOTO in shown else None,
    }
    for field in OVERRIDABLE_FIELDS:
        card[field.value] = visible(field)
    return card


def team_names_by_attendee(event, attendee_ids):
    names = {}
    teams = Team.objects.for_event(event).filter(
        attendees__in=attendee_ids
    ).prefetch_related('attendees')
    for team in teams:
        for attendee in team.attendees.all():
            names[attendee.id] = team.name
    return names


def build_cards(event, rsvps):
    """Cards for many RSVPs with one team lookup instead of one per card."""
    rsvps = list(rsvps)
    names = team_names_by_attendee(event, [r.attendee_id for r in rsvps])
    return [build_card(r, names.get(r.attendee_id)) for r in rsvps]


def full_card(rsvp):
    """The attendee's own card with every field shown, so the settings UI can
    preview any visibility choice without a round trip. Only ever returned to
    the attendee themselves."""
    everything = copy.copy(rsvp)
    everything.directory_listed = True
    everything.profile_visible_fields = list(ShareableProfileField.values)
    card = build_cards(rsvp.event, [everything])[0]
    card['directory_listed'] = rsvp.directory_listed is True
    return card
