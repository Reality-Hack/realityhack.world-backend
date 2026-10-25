"""
Push an event's projects and judges to the Gavel judging app.

Gavel upserts by (event external_id, record external_id), so a sync can be
re-run any number of times without creating duplicates. RH.world IDs (UUIDs)
are used as the external IDs on the Gavel side.

Payload sent to POST {GAVEL_URL}/api/sync/<event_id>:

    {
        "event": {"external_id": "<event uuid>", "name": "..."},
        "projects": [
            {"external_id": "<project uuid>", "name": "...", "location": "...",
             "zone": "...", "description": "...", "link": "...", "tags": [...]}
        ],
        "judges": [
            {"external_id": "<attendee uuid>", "name": "...", "email": "...",
             "description": "..."}
        ]
    }
"""
import logging
from dataclasses import dataclass, field

import requests
from django.conf import settings
from django.db.models import Prefetch

from infrastructure.models import (
    Attendee,
    Event,
    EventDestinyHardware,
    EventRsvp,
    EventTrack,
    GavelSyncLog,
    ParticipationClass,
    Project,
    Track,
)

logger = logging.getLogger(__name__)


class GavelSyncError(Exception):
    pass


@dataclass
class GavelPayload:
    event: Event
    projects: list[dict] = field(default_factory=list)
    judges: list[dict] = field(default_factory=list)
    # Projects left out of the sync, with the reason, for the admin preview
    skipped_projects: list[dict] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "event": {"external_id": str(self.event.id), "name": self.event.name},
            "projects": self.projects,
            "judges": self.judges,
        }


def is_community_hack(team) -> bool:
    return team.community_hack or Track.COMMUNITY_HACKS in (team.tracks or [])


def project_location(table) -> str:
    location = table.location
    if location is None:
        return f"Table {table.number}"
    return f"{location.get_room_display()}, Table {table.number}"


def project_tags(team) -> list[str]:
    tags = [track.code for track in team.event_tracks.all()]
    tags += [hardware.code for hardware in team.event_destiny_hardware.all()]
    if team.hardware_hack:
        tags.append("HardwareHack")
    if team.startup_hack:
        tags.append("StartupHack")
    return tags


def project_to_gavel(project: Project) -> dict:
    team = project.team
    table = team.table
    return {
        "external_id": str(project.id),
        "name": project.name,
        "location": project_location(table),
        "zone": table.location.get_building_display() if table.location else "",
        # The user-submitted description is deliberately left out
        "description": f"By {team.name}",
        "link": team.devpost_url or project.submission_location or "",
        "tags": project_tags(team),
    }


def judge_to_gavel(rsvp: EventRsvp) -> dict:
    attendee: Attendee = rsvp.attendee
    return {
        "external_id": str(attendee.id),
        "name": f"{attendee.first_name} {attendee.last_name}".strip(),
        "email": attendee.email,
        "description": rsvp.sponsor_company.name if rsvp.sponsor_company else "",
    }


def build_payload(event: Event) -> GavelPayload:
    payload = GavelPayload(event=event)

    projects = (
        Project.objects.for_event(event)
        .select_related("team__table__location")
        .prefetch_related(
            Prefetch("team__event_tracks", EventTrack.objects.for_event(event)),
            Prefetch(
                "team__event_destiny_hardware",
                EventDestinyHardware.objects.for_event(event),
            ),
        )
        .order_by("name")
    )
    for project in projects:
        team = project.team
        if team is None:
            reason = "no team"
        elif is_community_hack(team):
            reason = "community hack"
        elif team.table is None:
            reason = "no table assigned"
        else:
            payload.projects.append(project_to_gavel(project))
            continue
        payload.skipped_projects.append(
            {"external_id": str(project.id), "name": project.name, "reason": reason}
        )

    judges = (
        EventRsvp.objects.for_event(event)
        .filter(participation_class=ParticipationClass.JUDGE, attendee__isnull=False)
        .exclude(status=EventRsvp.Status.CANCELED)
        .select_related("attendee", "sponsor_company")
        .order_by("attendee__last_name", "attendee__first_name")
    )
    payload.judges = [judge_to_gavel(rsvp) for rsvp in judges]

    return payload


def _post_to_gavel(path: str, json: dict | None = None) -> dict:
    if not settings.GAVEL_URL or not settings.GAVEL_SYNC_TOKEN:
        raise GavelSyncError("GAVEL_URL and GAVEL_SYNC_TOKEN must be configured")
    response = requests.post(
        f"{settings.GAVEL_URL.rstrip('/')}{path}",
        json=json,
        headers={"Authorization": f"Bearer {settings.GAVEL_SYNC_TOKEN}"},
        timeout=settings.GAVEL_SYNC_TIMEOUT,
    )
    if not response.ok:
        raise GavelSyncError(
            f"Gavel returned {response.status_code}: {response.text[:500]}"
        )
    try:
        return response.json()
    except ValueError:
        return {}


def _run(event, action, triggered_by, path, payload=None) -> GavelSyncLog:
    log = GavelSyncLog(
        event=event,
        action=action,
        triggered_by=triggered_by,
        project_count=len(payload.projects) if payload else 0,
        judge_count=len(payload.judges) if payload else 0,
    )
    try:
        log.response = _post_to_gavel(path, payload.to_json() if payload else None)
        log.status = GavelSyncLog.Status.SUCCESS
    except (GavelSyncError, requests.RequestException) as e:
        logger.exception("Gavel %s failed for event %s", log.get_action_display(), event.id)
        log.status = GavelSyncLog.Status.FAILED
        log.error = str(e)
    log.save()
    return log


def sync_event(event: Event, triggered_by: Attendee | None = None) -> GavelSyncLog:
    """Push all of the event's judgeable projects and judges to Gavel."""
    payload = build_payload(event)
    return _run(
        event, GavelSyncLog.Action.SYNC, triggered_by, f"/api/sync/{event.id}", payload
    )


def clear_event(event: Event, triggered_by: Attendee | None = None) -> GavelSyncLog:
    """Ask Gavel to remove the event's synced data (Gavel keeps anything voted on)."""
    return _run(
        event, GavelSyncLog.Action.CLEAR, triggered_by, f"/api/sync/{event.id}/clear"
    )
