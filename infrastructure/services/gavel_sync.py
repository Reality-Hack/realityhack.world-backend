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
    POST {GAVEL_URL}/api/events/<event_id>/invites  {"external_ids": [...]} or {"only": "unsent"}
    POST {GAVEL_URL}/api/events/<event_id>/state    {"closed": bool} and/or {"archived": bool}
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
        "send_invites": false,
        "allow_deactivate": {"projects": ["<project uuid>"], "judges": []}
    }

Gavel refuses (409, "deactivation_confirmation_required") a sync that would
deactivate more than its limit unless each record is in allow_deactivate, and
once judging has started it doesn't deactivate anything.

Gavel's responses are checked against the serializers in
infrastructure/serializers.py (GavelSyncResultSerializer etc.) and then passed
through to the frontend unchanged, except that sync results also get:

- "skipped_projects": projects that were left out, and why
- "records": Gavel's per-record "changes" combined with RH.world data, one row
  per project or judge with a status and the IDs the frontend links to (see
  build_records)
 Gavel's 4xx errors that describe the
request (400, 404, 409) are passed through with their status code and body;
anything else becomes a 502.
"""
import logging
import uuid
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
    # Everything the payload was built from, by external_id, so sync results
    # can be matched back to RH.world (includes skipped projects)
    project_objects: dict[str, Project] = field(default_factory=dict)
    judge_rsvps: dict[str, EventRsvp] = field(default_factory=dict)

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
        payload.project_objects[str(project.id)] = project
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
    for rsvp in judges:
        payload.judges.append(judge_to_gavel(rsvp))
        payload.judge_rsvps[str(rsvp.attendee_id)] = rsvp

    return payload


# Gavel's per-record action -> the status the frontend shows
RECORD_STATUSES = {
    "created": "new",
    "updated": "changed",
    "reactivated": "changed",
    "unchanged": "synced",
    "locked": "locked",
    "deactivated": "removed",
    "deactivation_blocked": "deactivation_blocked",
}


def _uuids(values) -> list[uuid.UUID]:
    """The values that are UUIDs; anything else can't be an RH.world ID."""
    ids = []
    for value in values:
        try:
            ids.append(uuid.UUID(str(value)))
        except ValueError:
            pass
    return ids


def _project_record(external_id, project, entry, status, skipped_reason=None) -> dict:
    team = project.team if project else None
    return {
        "external_id": external_id,
        "project_id": str(project.id) if project else None,
        "name": (project.name or (team.name if team else None)) if project else entry.get("name"),
        "team_id": str(team.id) if team else None,
        "team_name": team.name if team else None,
        "location": project_location(team.table) if team and team.table else None,
        "status": status,
        "changes": entry.get("changes", {}),
        "missing": entry.get("missing", False),
        "skipped_reason": skipped_reason,
    }


def _judge_record(external_id, attendee, rsvp, entry, status) -> dict:
    if attendee is not None:
        name = f"{attendee.first_name} {attendee.last_name}".strip() or attendee.email
    else:
        name = entry.get("name")
    invite = entry.get("invite") or {}
    return {
        "external_id": external_id,
        "attendee_id": str(attendee.id) if attendee else None,
        "name": name,
        "email": attendee.email if attendee else None,
        "sponsor_company": (
            rsvp.sponsor_company.name if rsvp and rsvp.sponsor_company else None
        ),
        "status": status,
        "changes": entry.get("changes", {}),
        "missing": entry.get("missing", False),
        "invite_status": invite.get("status", "unknown"),
        "invite_sent_at": invite.get("sent_at"),
        "invite_error": invite.get("error"),
    }


def build_records(payload: GavelPayload, changes: dict) -> dict:
    """
    One row per project and judge, from Gavel's per-record changes and the
    projects that weren't sent. Records Gavel has but we didn't send (e.g. a
    project deleted, or a judge who cancelled) are looked up so they still
    show RH.world names and link to their team where they exist.

    A project that was skipped this time but is still in Gavel appears once,
    with Gavel's status (e.g. "removed") and the skipped reason.
    """
    project_changes = changes.get("projects", [])
    judge_changes = changes.get("judges", [])

    # records Gavel has that weren't in the payload
    missing_projects = [
        e["external_id"] for e in project_changes
        if e["external_id"] not in payload.project_objects
    ]
    missing_judges = [
        e["external_id"] for e in judge_changes
        if e["external_id"] not in payload.judge_rsvps
    ]
    other_projects = {
        str(p.id): p for p in Project.objects.for_event(payload.event)
        .filter(id__in=_uuids(missing_projects))
        .select_related("team__table__location")
    }
    attendees = {
        str(a.id): a for a in Attendee.objects.filter(id__in=_uuids(missing_judges))
    }
    skipped = {p["external_id"]: p["reason"] for p in payload.skipped_projects}

    projects = []
    for entry in project_changes:
        external_id = entry["external_id"]
        project = payload.project_objects.get(external_id) or other_projects.get(external_id)
        projects.append(_project_record(
            external_id, project, entry, RECORD_STATUSES[entry["action"]],
            skipped_reason=skipped.pop(external_id, None),
        ))
    # skipped projects that Gavel doesn't have (or wasn't asked about)
    for external_id, reason in skipped.items():
        projects.append(_project_record(
            external_id, payload.project_objects[external_id], {}, "skipped",
            skipped_reason=reason,
        ))

    judges = []
    for entry in judge_changes:
        external_id = entry["external_id"]
        rsvp = payload.judge_rsvps.get(external_id)
        attendee = rsvp.attendee if rsvp else attendees.get(external_id)
        judges.append(_judge_record(
            external_id, attendee, rsvp, entry, RECORD_STATUSES[entry["action"]],
        ))

    return {"projects": projects, "judges": judges}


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


def gavel_admin_url() -> str | None:
    """Gavel's admin page as browsers reach it, if GAVEL_PUBLIC_URL is set."""
    if not settings.GAVEL_PUBLIC_URL:
        return None
    return f"{settings.GAVEL_PUBLIC_URL.rstrip('/')}/admin/"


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
    allow_deactivate: dict | None = None,
) -> dict:
    """
    Push all of the event's judgeable projects and judges to Gavel. With
    dry_run, Gavel reports what would change without saving anything; dry
    runs aren't logged.

    The result is Gavel's response plus "skipped_projects": projects that
    weren't sent (e.g. no table assigned), so admins can fix them, and
    "records": every project and judge with its status (see build_records).

    Invites are never requested on a dry run. Gavel also refuses to send them
    then; this is a second safeguard.

    allow_deactivate ({"projects": [...], "judges": [...]}, external_ids)
    approves deactivations over Gavel's limit. Without it, such a sync fails
    with a 409 listing them, which is logged like any other failure.
    """
    if dry_run:
        send_invites = False
    payload = build_payload(event)
    body = dict(payload.to_json(), dry_run=dry_run, send_invites=send_invites)
    if allow_deactivate:
        body["allow_deactivate"] = allow_deactivate

    def call():
        result = _gavel_json(_gavel_request("POST", f"/api/events/{event.id}/sync", body))
        result["skipped_projects"] = payload.skipped_projects
        _check(serializers.GavelSyncResultSerializer, result)
        # older Gavels don't report per-record changes
        if "changes" in result:
            result["records"] = build_records(payload, result["changes"])
        return result

    if dry_run:
        return call()
    return _logged(event, GavelSyncLog.Action.SYNC, triggered_by, call)


def send_invites(event: Event, request: dict) -> dict:
    """
    Have Gavel email login links to the event's judges: {"external_ids":
    [attendee IDs]} or {"only": "unsent"}. Returns who was queued. Not logged;
    each judge's invite status shows on the Judging Sync page.
    """
    result = _gavel_json(_gavel_request("POST", f"/api/events/{event.id}/invites", request))
    return _check(serializers.GavelInviteResultSerializer, result)


def set_event_state(event: Event, state: dict) -> dict:
    """
    Open or close judging for the event, or archive it (see
    GavelEventStateRequestSerializer). Returns Gavel's event summary.
    """
    result = _gavel_json(_gavel_request("POST", f"/api/events/{event.id}/state", state))
    return _check(serializers.GavelEventSummarySerializer, result)


def clear_event(event: Event, triggered_by: Attendee | None = None) -> dict:
    """Remove the event's projects and judges from Gavel (it disables anything voted on)."""
    def call():
        result = _gavel_json(_gavel_request("POST", f"/api/events/{event.id}/clear"))
        return _check(serializers.GavelClearResultSerializer, result)

    return _logged(event, GavelSyncLog.Action.CLEAR, triggered_by, call)
