"""
Push an event's projects and judges to the Gavel judging app.

Gavel scopes everything by event, using the RH.world event ID as the Gavel
event's external_id, and upserts projects and judges by their RH.world IDs.
A sync can therefore be re-run any number of times without creating
duplicates. Projects or judges that drop out of RH.world are disabled in
Gavel (not deleted, so votes stay valid), and records an admin has edited by
hand in Gavel are locked and left alone by syncs.

Gavel endpoints used (bearer token = Gavel's SYNC_API_TOKEN):

    GET  {GAVEL_URL}/api/events/<event_id>        current counts; 404 if never synced
    POST {GAVEL_URL}/api/events/<event_id>/sync   body below
    POST {GAVEL_URL}/api/events/<event_id>/clear

Sync body:

    {
        "name": "<event name>",
        "projects": [
            {"external_id": "<project uuid>", "name": "...", "location": "...",
             "description": "..."}
        ],
        "judges": [
            {"external_id": "<attendee uuid>", "name": "...", "email": "...",
             "description": "..."}
        ],
        "dry_run": false,
        "send_invites": false
    }

Gavel's responses are checked against the serializers in
infrastructure/serializers.py (GavelSyncResultSerializer etc.) and then passed
through to the frontend unchanged, except that sync results also list the
projects that were left out and why. Gavel's 4xx errors that describe the
request (400, 404, 409) are passed through with their status code and body;
anything else becomes a 502.
"""
import logging
from dataclasses import dataclass, field

import requests
from django.conf import settings

from infrastructure import serializers
from infrastructure.models import (
    Attendee,
    Event,
    EventRsvp,
    GavelSyncLog,
    ParticipationClass,
    Project,
    Track,
)

logger = logging.getLogger(__name__)


# Gavel errors about the request itself, passed through to our caller as-is.
# Others (e.g. 401 for a bad sync token, or a 5xx) are our problem, not the
# caller's, so they become a 502.
PASSTHROUGH_STATUSES = {400, 404, 409}


class GavelSyncError(Exception):
    """
    status_code is what our endpoint responds with. body holds Gavel's JSON
    error body when it's passed through (e.g. "code" and "details").
    """

    def __init__(self, message, status_code=502, body: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body or {}

    def to_response(self) -> dict:
        return {**self.body, "error": str(self)}


@dataclass
class GavelPayload:
    event: Event
    projects: list[dict] = field(default_factory=list)
    judges: list[dict] = field(default_factory=list)
    # Projects left out of the sync, with the reason
    skipped_projects: list[dict] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "name": self.event.name,
            "projects": self.projects,
            "judges": self.judges,
        }


def is_community_hack(team) -> bool:
    return team.community_hack or Track.COMMUNITY_HACKS in (team.tracks or [])


def project_location(table) -> str:
    """
    Where judges find the project, e.g. "Stata: 32-124, Table 7 (floor 2)".
    The building and room are left out when the table has no location, and
    the floor when it isn't set.
    """
    place = f"Table {table.number}"
    location = table.location
    if location is not None:
        place = f"{location.get_building_display()}: {location.get_room_display()}, {place}"
    floor = (table.floor or "").strip()
    if floor:
        # floor is free text; don't turn "2nd floor" into "floor 2nd floor"
        place += f" ({floor})" if "floor" in floor.lower() else f" (floor {floor})"
    return place


def project_to_gavel(project: Project) -> dict:
    team = project.team
    return {
        "external_id": str(project.id),
        "name": project.name or team.name,
        "location": project_location(team.table),
        # The user-submitted description is deliberately left out
        "description": f"By {team.name}",
    }


def judge_to_gavel(rsvp: EventRsvp) -> dict:
    attendee: Attendee = rsvp.attendee
    return {
        "external_id": str(attendee.id),
        "name": f"{attendee.first_name} {attendee.last_name}".strip() or attendee.email,
        "email": attendee.email,
        "description": rsvp.sponsor_company.name if rsvp.sponsor_company else "",
    }


def build_payload(event: Event) -> GavelPayload:
    payload = GavelPayload(event=event)

    projects = (
        Project.objects.for_event(event)
        .select_related("team__table__location")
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
        .filter(participation_class=ParticipationClass.JUDGE)
        .exclude(status=EventRsvp.Status.CANCELED)
        .select_related("attendee", "sponsor_company")
        .order_by("attendee__last_name", "attendee__first_name")
    )
    payload.judges = [judge_to_gavel(rsvp) for rsvp in judges]

    return payload


def _gavel_request(
    method: str, path: str, json: dict | None = None, timeout: int | None = None,
) -> requests.Response:
    if not settings.GAVEL_URL or not settings.GAVEL_SYNC_TOKEN:
        raise GavelSyncError(
            "Gavel sync isn't configured (GAVEL_URL and GAVEL_SYNC_TOKEN)", status_code=503
        )
    try:
        return requests.request(
            method,
            f"{settings.GAVEL_URL.rstrip('/')}{path}",
            json=json,
            headers={"Authorization": f"Bearer {settings.GAVEL_SYNC_TOKEN}"},
            timeout=timeout or settings.GAVEL_SYNC_TIMEOUT,
        )
    except requests.RequestException as e:
        raise GavelSyncError(f"Couldn't reach Gavel: {e}")


def _gavel_json(response: requests.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not response.ok:
        message = body.get("error") if isinstance(body, dict) else None
        error = f"Gavel returned {response.status_code}: {message or response.text[:500]}"
        if response.status_code in PASSTHROUGH_STATUSES and isinstance(body, dict):
            raise GavelSyncError(error, status_code=response.status_code, body=body)
        raise GavelSyncError(error)
    if not isinstance(body, dict):
        raise GavelSyncError("Gavel returned a response that isn't a JSON object")
    return body


def _check(serializer_class, body: dict) -> dict:
    """
    Raise a GavelSyncError (502) if Gavel's response doesn't have the expected
    shape. Returns the body unchanged; extra fields are allowed through.
    """
    checked = serializer_class(data=body)
    if not checked.is_valid():
        raise GavelSyncError(f"Gavel returned an unexpected response: {checked.errors}")
    return body


def _logged(event, action, triggered_by, call) -> dict:
    try:
        result = call()
    except GavelSyncError as e:
        logger.warning("Gavel %s failed for event %s: %s", action, event.id, e)
        GavelSyncLog.objects.create(
            event=event, action=action, triggered_by=triggered_by,
            status=GavelSyncLog.Status.ERROR, error=str(e),
        )
        raise
    GavelSyncLog.objects.create(
        event=event, action=action, triggered_by=triggered_by,
        status=GavelSyncLog.Status.SUCCESS, result=result,
    )
    return result


def get_event_summary(event: Event) -> dict | None:
    """What Gavel currently holds for the event, or None if it's never been synced."""
    response = _gavel_request(
        "GET", f"/api/events/{event.id}", timeout=settings.GAVEL_STATUS_TIMEOUT,
    )
    if response.status_code == 404:
        return None
    return _check(serializers.GavelEventSummarySerializer, _gavel_json(response))


def sync_event(
    event: Event,
    triggered_by: Attendee | None = None,
    dry_run: bool = False,
    send_invites: bool = False,
) -> dict:
    """
    Push all of the event's judgeable projects and judges to Gavel. With
    dry_run, Gavel reports what would change without saving anything; dry
    runs aren't logged.

    The result is Gavel's response plus "skipped_projects": projects that
    weren't sent (e.g. no table assigned), so admins can fix them.

    Invites are never requested on a dry run. Gavel also refuses to send them
    then; this is a second safeguard.
    """
    if dry_run:
        send_invites = False
    payload = build_payload(event)
    body = dict(payload.to_json(), dry_run=dry_run, send_invites=send_invites)

    def call():
        result = _gavel_json(_gavel_request("POST", f"/api/events/{event.id}/sync", body))
        result["skipped_projects"] = payload.skipped_projects
        return _check(serializers.GavelSyncResultSerializer, result)

    if dry_run:
        return call()
    return _logged(event, GavelSyncLog.Action.SYNC, triggered_by, call)


def clear_event(event: Event, triggered_by: Attendee | None = None) -> dict:
    """Remove the event's projects and judges from Gavel (it disables anything voted on)."""
    def call():
        result = _gavel_json(_gavel_request("POST", f"/api/events/{event.id}/clear"))
        return _check(serializers.GavelClearResultSerializer, result)

    return _logged(event, GavelSyncLog.Action.CLEAR, triggered_by, call)
