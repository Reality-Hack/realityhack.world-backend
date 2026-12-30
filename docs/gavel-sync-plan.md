# Gavel sync — fixes and development plan

**Status:** Proposed (captured 2026-12-24). Phases 1–7 should ship before the next event that uses Gavel.
**Scope:** `gavel` (Flask judging app), `realityhack.world-backend`, `realityhack.world-frontend`.

## How it works today

```
Frontend (/judging-sync page, linked from the side nav)
  └─ src/app/api/gavel.ts  ──fetch──▶  Backend  (@keycloak_roles([ADMIN]))
                                         GET  /events/{id}/gavel-sync   → status + history
                                         POST /events/{id}/gavel-sync   → sync (dry_run, send_invites)
                                         POST /events/{id}/gavel-clear  → clear
                                           │  infrastructure/services/gavel_sync.py
                                           │  (builds payload, logs GavelSyncLog, bearer GAVEL_SYNC_TOKEN)
                                           ▼
                                        Gavel
                                         GET  /api/events/<external_id>
                                         POST /api/events/<external_id>/sync
                                         POST /api/events/<external_id>/clear
                                           │  gavel/controllers/api.py → gavel/sync.py
                                           ▼
                                        Postgres (Event, Item, Annotator, Decision)
                                        Redis → Celery worker → SMTP (invite emails)
```

- **Events are matched on the RH.world event ID.** Checked: the backend puts `event.id` (a UUID) in the URL path for status, sync and clear. Gavel looks it up with `Event.by_external_id`, and `Event.external_id` is unique. The event name is sent in the body for display only. A sync updates `Event.name` but is never matched on it. Phase 1 adds a test so this can't regress, and validates that the path ID is a UUID.
- **Records are scoped per event.** `Item` and `Annotator` have `event_id` and `external_id`, unique on `(event_id, external_id)`. Judges are only offered projects from their own event (`preferred_items` in `gavel/controllers/judge.py`).
- **Sync** (`_upsert` in `gavel/sync.py`) matches records only by `(event, external_id)`. Records with no match are created. Matched records get their fields updated and are reactivated. Synced records missing from the payload are deactivated (`deactivate_missing`, on by default). Records with no `external_id`, such as CSV imports, are never matched.
- **Returning judges** get a new `Annotator` in each new event, with a new secret, default `alpha`/`beta`, and no history. Their old record and login link stay in the old event.
- **`locked`** is set by `lock_if_synced` when an admin edits, enables or disables a synced record in Gavel's admin. Sync then skips that record entirely until someone clicks **Unlock**. It has nothing to do with votes.
- **Clear** deletes the event's projects and judges, or deactivates any that appear in a `Decision`. The `Event` row stays.
- **Invites** are queued with `send_emails.delay()`. A separate Celery worker (`celery -A gavel:celery worker`) actually sends them. Only judges created in the current sync are invited.
- **Backend payload** (`build_payload`) skips projects with no team, community hacks, and projects with no table. These are returned as `skipped_projects`.
- **Frontend access:** `admin.judgingSync` is granted to full admins when `VITE_IS_GAVEL_SYNC_ENABLED` is on (`src/lib/access/capabilities.ts`). It appears as a side-nav item in `src/hooks/useNavigationAccess.tsx`. The page also checks `isAdmin` itself.

## Problems found

| # | Problem | Where | Impact |
|---|---|---|---|
| P1 | `dry_run` is ignored. Every preview commits, and can send real invites. | `api_event_sync` in `gavel/controllers/api.py` never reads it | Preview changes Gavel, can email judges, and isn't logged by the backend. The page shows "Sync complete" because the response has no `dry_run`. |
| P2 | Requests are checked by hand-written type checks | `_clean_records` in `gavel/sync.py` and the body checks in `api.py` | Long, fragile `isinstance` chains. Each new field (`allow_deactivate`, `dry_run`, invites) adds more. Pydantic is declared in Gavel's `pyproject.toml` but no code uses it. `pyproject.toml` isn't committed, and pydantic isn't in the `requirements.txt` the Dockerfile installs. |
| P3 | Generated response types are `{[key: string]: unknown}` | Backend declares `OpenApiTypes.OBJECT` / `JSONField` | The frontend keeps hand-written types in `gavel.ts`, and they've already drifted (`dry_run`). |
| P4 | Gavel's errors are flattened | `_gavel_json` raises `GavelSyncError` with status 502 and only a message | The frontend can't act on structured errors such as validation details or the 409 in Phase 5. |
| P5 | Access is tied to the full admin role and lives in the side nav | `capabilities.ts`, `useNavigationAccess.tsx`, backend `@keycloak_roles([ADMIN])` | Access to Gavel can't be granted on its own, and the page sits outside the admin area. |
| P6 | Preview only shows counts | Sync response | Organizers can't see which teams or judges will change, which are already in Gavel, or quickly fix a skipped team. |
| P7 | Nothing stops a sync from deactivating records in bulk | `deactivate_missing` in `_upsert` | Cleared tables, community hack flags, or an empty query can disable projects mid-judging. |
| P8 | Invite delivery can't be seen or retried | `email_invite_links`, `send_emails` | `invites_sent` counts emails *queued*. With no worker running, invites sit in Redis and no error appears. Failed invites can't be sent again. |
| P9 | Judging can't be opened or closed per event, and old links still work | Global `SETTING_CLOSED`, and `/login/<secret>/` doesn't check the event | Closing judging closes every event. Last year's links still log judges in to last year's projects. |
| P10 | Results aren't scoped by event | `/api/decisions.csv` and the admin vote counts use `Decision.query.all()` | Results for one event include other events' votes. |
| P11 | You can't see which records are locked | Sync returns only a `locked` count | Organizers can't tell which records stopped receiving updates. |
| P12 | CSV-imported records can't be adopted by sync | `_upsert` filters `external_id != None` | Syncing an event that was imported by CSV duplicates every project and judge. |
| P13 | Gavel has no test suite | — | Changes to Gavel can't be checked automatically. |
| P14 | Setup knowledge isn't written down | READMEs | Local setup details (Gavel URL, worker, `server_name`, tokens, role) were only found by debugging. |

## Phase 1 — Gavel foundations: tests, Pydantic, fixed preview (P1, P2, P13)

**Done 2026-12-26 (not yet committed).** Both repos' tests pass: 28 in Gavel, 16 in the backend's `tests_gavel_sync`. Two places differ from the original plan:
- Gavel's response models are used for sync and clear responses. `event_summary` still returns a dict, because the admin template reads it.
- A body that isn't a JSON object, or that's missing, is still a 400, instead of being treated as `{}`.

**Gavel**
- [x] Commit `pyproject.toml` / `uv.lock`, and add `pydantic>=2` to `requirements.txt`, which the Dockerfile installs.
- [x] Add a minimal pytest setup: a Flask test client, an in-memory SQLite database (`DB_URI=sqlite://`), and helpers for the sync token and creating records. Build the schema with `migrations.upgrade()`. Its DDL (`ALTER TABLE … ADD COLUMN`, `REFERENCES`) works on SQLite, so the migrations get tested too. Tests for concurrent syncs and row locking are out of scope on SQLite.
- [x] Add `gavel/schemas.py` with Pydantic models for the API:
  - `SyncRecord` base: `external_id: constr(strip_whitespace=True, min_length=1, max_length=64)`, `name: constr(strip_whitespace=True, min_length=1)`, other text fields defaulting to `""`, and a `field_validator` that turns integer IDs into strings.
  - `ProjectRecord(SyncRecord)` with `location` and `description`. `JudgeRecord(SyncRecord)` with `email` and `description`.
  - `SyncRequest`: `name: str | None`, `projects: list[ProjectRecord] | None`, `judges: list[JudgeRecord] | None`, `deactivate_missing: bool = True`, `send_invites: bool = False`, `dry_run: bool = False`. A `model_validator` rejects duplicate `external_id`s. Later phases add fields here.
  - Response models (`RecordCounts`, `RecordTotals`, `EventSummary`, `SyncResult`, `ClearResult`) so responses are built with `model_dump()` instead of hand-built dicts.
- [x] Replace `_clean_records` and the `isinstance(body, dict)` checks in `api.py` with `SyncRequest.model_validate(request.get_json(silent=True) or {})`. Return a 400 like `{"error": "Invalid sync request", "code": "validation_error", "details": e.errors(include_url=False)}` for every validation failure.
- [x] Validate the `<external_id>` path value as a UUID in the sync, clear and summary routes. This uses Flask's `<uuid:external_id>` converter, so a non-UUID ID gets a JSON 404 from a handler for `/api/*` paths. The CSRF check now skips POSTs that match no route, so they get that 404 instead of a 403.
- [x] In `api_event_sync`, when `dry_run` is true, run `sync_event` and then `db.session.rollback()` instead of committing, and never call `email_invite_links`. Include `"dry_run"` in the response.
- [x] Tests:
  - validation errors for each bad input that `_clean_records` used to catch
  - a dry run leaves the database unchanged and sends no invites
  - a dry run returns the same counts the real sync then reports
  - a real sync commits
  - events are matched on `external_id`: renaming the event doesn't create a second one
  - a path ID that isn't a UUID gets a JSON 404

**Backend**
- [x] In `sync_event`, force `send_invites=False` when `dry_run` is true, as a second safeguard, with a test.

## Phase 2 — Typed API and error passthrough (P3, P4)

**Done 2026-12-28 (not yet committed),** on `gavel-sync-phase-2` in the backend and frontend. Backend `tests_gavel_sync`: 24 pass. Frontend: `tsc`, `vitest` (25) and `vite build` pass. Differences from the original plan:
- Only Gavel 401, 403 and 5xx become a 502. A rejected sync token is a server problem, so it must not reach the frontend as a 401.
- Only the Gavel types were added to `src/types`. #244 then caught up the rest of the committed types. Checked after rebasing onto #244: the Gavel models, Gavel exports and `endpoints.ts` all match a fresh `gen-types` exactly.
- `getApiErrorMessage` now reads `{error: "..."}` bodies as well as DRF's. The event middleware and several views use that shape too.
- `main` briefly didn't build: #245 added `gavelSync` to `routeAccess.test.ts` before the flag existed on `main`. release-12.17.26 (#244) fixed this by bringing over the flag, its use in `capabilities.ts`, and the deploy configs. `fly.toml` sets `VITE_IS_GAVEL_SYNC_ENABLED=true`; `fly.production.toml` doesn't, so production hides the page until it's set there.
- The sync mutation shares the status query's SWR key, so it's created with `revalidate: false` to stop previews from reloading the status. The page reloads status explicitly after a real sync or clear.

This comes before the later phases so their response changes reach the frontend by regenerating types.

**Backend**
- [x] Add DRF serializers matching Gavel's Pydantic response models:
  - `GavelRecordCountsSerializer`
  - `GavelRecordTotalsSerializer`
  - `GavelEventSummarySerializer`
  - `GavelSyncResultSerializer`
  - `GavelClearResultSerializer`
- [x] Use them in `@extend_schema(responses=…)` and in `GavelSyncStatusSerializer.gavel`. For `GavelSyncLogSerializer.result`, use `@extend_schema_field(PolymorphicProxySerializer(...))` so it generates as a union of the sync and clear results.
- [x] Validate Gavel's responses with these serializers in `_gavel_json`, replacing its `isinstance` checks. A response that doesn't match raises a clear `GavelSyncError`.
- [x] `GavelSyncError` keeps Gavel's status code and JSON body. `_gavel_error` passes 4xx responses through as `{error, code?, details?, ...}`. Errors from failing to reach Gavel stay 502 or 503.
- [x] Declare the error responses in the schema (400, 409, 502, 503).
- [x] Use a shorter timeout for the status GET than for sync, so the page fails fast when Gavel is down.

**Frontend**
- [x] Run `pnpm gen-types`. `EventsGavelSyncCreate200` and `EventsGavelClearCreate200` are replaced by named `GavelSyncResult` and `GavelClearResult` types. Those unnamed types were only named after their status code because the backend declared a schema without a name.
- [x] Check the generated types are the way to confirm the backend schema is right. `schema.yml` isn't tracked or read by anything; orval reads the live `/schema/spectacular/` endpoint. If a serializer annotation is wrong, drf-spectacular only warns and falls back to an untyped object. So check that `GavelSyncResult`, `GavelClearResult` and the `gavel` and `result` fields come out typed, not `{[key: string]: unknown}`.
- [x] Move the page to `useEventsGavelSyncRetrieve`, `useEventsGavelSyncCreate` and `useEventsGavelClearCreate`. After a sync or clear, call `mutate(getEventsGavelSyncRetrieveKey(eventId))` to refresh.
- [x] Use `getApiErrorMessage` for toasts.
- [x] Delete `src/app/api/gavel.ts`, including the mock and `VITE_GAVEL_SYNC_MOCK`. Remove the mock banner from the page and the flag from the `.env` files.

## Phase 3 — Access: a `gavel` role and a tile on the admin dashboard (P5)

**Code done 2026-12-29 (not yet committed),** on `gavel-sync-phase-3` in the backend and frontend. **The Keycloak role still has to be created and assigned before the backend deploys.**

The `gavel` role alone grants Gavel features, and admin alone doesn't include it. This was first built as "admin plus gavel" and changed to gavel only: the role goes to a few trusted people on purpose, the check stays a plain `keycloak_roles`, and a judging lead can later get it without full admin. The cost is no safety net if the role is assigned to the wrong person.

**Keycloak**
- [ ] Create the client role `gavel:<EVENT_YEAR>` and assign it to the people who run judging. This follows the current year-suffixed roles. `docs/event-scoped-auth-plan.md` will convert it along with the others.

**Backend**
- [x] Add `KeycloakRoles.GAVEL = f"gavel:{EVENT_YEAR}"`.
- [x] Gate `gavel_sync_view` and `gavel_clear_view` with `@keycloak_roles([KeycloakRoles.GAVEL])`, replacing `ADMIN`. Later Gavel endpoints (invites, event state) use the same check.
- [x] Tests: gavel alone, and admin plus gavel, are allowed. Admin without gavel, and other roles, get a 403 and Gavel is never called. The test middleware's default roles now include `GAVEL`, so existing endpoint tests keep passing; the refused cases use `X-Test-Roles`.

**Frontend**
- [x] Add `isGavelAdmin` to `RoleFlags` and `AuthContext`, from `session.roles.includes('gavel')`.
- [x] `grant(flags.gavelSync && isGavelAdmin, 'admin.judgingSync')`.
- [x] Move the route to `/admin/judging-sync` under `AdminLayout`, and the page file to `src/app/(dashboard)/admin/judging-sync/page.tsx`. The old `/judging-sync` path is dropped with no redirect, since it was never fully deployed.
- [x] Remove **Judging Sync** from the side nav and add a tile to `ADMIN_TILES`.
- [x] The page's access check is renamed to `canManageJudgingSync`, and its message mentions the gavel role.
- [x] Tests in `routeAccess.test.ts`: gavel alone and admin plus gavel get the capability; admin, volunteer and organizer without it don't; the feature flag off hides it; both paths resolve and are allowed for gavel holders.
- Someone with gavel but no staff role can open `/admin/judging-sync` directly, but can't reach the `/admin` dashboard where the tile is. If gavel-only users ever become common, also grant `admin.dashboard` to gavel holders.

## Phase 4 — A more informative preview (P6, P11)

Goal: preview shows every team and judge, whether each one is already in Gavel, what will change, and why anything is skipped. Each team links to its admin page so organizers can fix it and preview again. This also covers P11 (seeing locked records).

**Gavel**
- [x] Every sync response, dry run or real, includes the change made to each record, alongside the counts:
  ```json
  "changes": {
    "projects": [
      {"external_id": "…", "name": "…", "action": "updated",
       "changes": {"location": {"from": "Table 3", "to": "Stata: 32-124, Table 7 (floor 1)"}}},
      {"external_id": "…", "name": "…", "action": "deactivated", "missing": true}
    ],
    "judges": [{"external_id": "…", "name": "…", "action": "unchanged", "changes": {}}]
  }
  ```
  - `action` is one of `created`, `updated`, `reactivated`, `unchanged`, `locked`, `deactivated`.
  - `_upsert` already goes through every record, so it records an entry wherever it adds to a count. The diff is worked out before rollback or commit, so a dry run and a real sync return the same list.
  - `changes` gives `{from, to}` per differing field, so the preview can show the old and new values.
  - `reactivated` (inactive → active) still counts toward `updated`, so the counts don't change shape.
  - `locked` entries list the fields sync would have changed (P11).
  - `missing: true` marks records in Gavel that aren't in the payload. They're deactivated, or reported as locked if locked. Their `name` comes from the Gavel record.
  - `unchanged` records are included so the preview can list every record.
  - Judge entries carry only synced fields (`name`, `email`, `description`), never `secret`.
  - Add these to the Pydantic `SyncResult` (`RecordChange`, `FieldChange`, `SyncChanges`).
  - Missing records are only reported when `deactivate_missing` is on (as with the counts). Records that are already inactive and still missing aren't reported.
- [x] Tests: each `action` is produced correctly. `changes` lists only the fields that differ, with the right `from`/`to`. Dry run and real sync return the same `changes`.

**Backend**
- [x] Combine Gavel's `changes` with RH.world data into `records` in the sync response:
  - **Projects:** `project_id`, `project_name`, `team_id`, `team_name`, `location`. `status` is one of:
    - `new`: not in Gavel yet
    - `changed`: in Gavel but out of date, or reactivated, with `changes` (`{from, to}` per field)
    - `synced`: in Gavel and up to date
    - `locked`: edited in Gavel and won't be updated, with the `changes` sync would have made
    - `removed`: in Gavel but no longer sent, so it will be deactivated
    - `skipped`: with `skipped_reason` (no team, community hack, no table)

    Skipped projects come from `build_payload`. `skipped_projects` stays for one release so the frontend can switch over.
  - **Judges:** `attendee_id`, `name`, `email`, `sponsor_company`, and the same `status` values, without `skipped`.
  - For `removed` records, look up the project or attendee by `external_id` to get RH.world names and team IDs where they still exist.
- [x] Add `GavelProjectRecordSerializer` / `GavelJudgeRecordSerializer` (and Gavel's `GavelRecordChangeSerializer`) to the schema. `records` is optional: it's left out if Gavel doesn't report `changes`.
- [x] Tests for each status, including a skipped project with no table and a removed project that was deleted in RH.world.

**Frontend**
- [x] The preview shows two tables, Projects and Judges, with a status badge, a filter by status, and the counts summary above.
- [x] Project rows link to the team's admin page, `/admin/teams/:team_id`. Skipped rows show the reason, for example "no table assigned", so the fix is one click away.
- [x] Judge rows link to `/admin/rsvp/judges?search=<email>`. There's no per-judge detail page, but this is a small change:
  - `Table` (`src/components/Table.tsx`) keeps its search text in `useState('')`. Add an `initialSearch` prop to start it from.
  - `RSVPTable` reads `?search=` with `useSearchParams` and passes it through.
  - If that turns out to be more involved, judge rows get no link. Project rows still link to their teams.
- [x] Changed rows show each field's old → new value. Locked rows show the values sync would have set, and "edited in Gavel, unlock there to resume syncing".
- [x] Run a dry run automatically when the page loads, and again after each sync or clear, so the tables always show the current state. That's safe once Phase 1 is done.
  - Dry runs aren't logged, so loading the page doesn't add history entries.
  - The **Preview** button becomes **Refresh**.

Notes from implementing it:
- A project skipped this time but still in Gavel appears once, as `removed` with its `skipped_reason`.
- Records with IDs that aren't RH.world UUIDs (e.g. CSV imports) still appear, with Gavel's name and no links.
- The regenerated types rename `ActionEnum` to `GavelSyncLogActionEnum`, since `action` now names two enums. Nothing else used it.

## Phase 5 — Guard against bulk deactivation (P7)

This builds on Phase 4: deactivations are the `deactivated` entries in `changes`.

Rules:
- **Before judging starts**, sync may deactivate up to a fixed number of records. Above that, the organizer has to approve the specific records.
- **After judging starts**, sync never deactivates anything. Creates and updates still apply, so adding a late judge or fixing a table still works. Records that would have been deactivated are reported, and an organizer disables them by hand in Gavel's admin. Doing it there also locks them.

**Gavel**
- [x] Add `Event.judging_started()`. It's true once any `Decision` exists for one of the event's judges. After Phase 7, it's also true once the event has been opened.
- [x] Add a setting `sync_max_deactivations`, a fixed count with a default of 5.
- [x] After judging starts, `_upsert` skips deactivation. Those records get `action: "deactivation_blocked"` in `changes` and add to a new `deactivation_blocked` count. The sync itself succeeds.
- [x] Before judging starts, if the sync would deactivate more than `sync_max_deactivations` records and they aren't all listed in the new `SyncRequest.allow_deactivate: {projects: list[str], judges: list[str]}`, roll back and return:
  ```json
  HTTP 409
  {
    "error": "Sync would deactivate 38 projects (limit 5)",
    "code": "deactivation_confirmation_required",
    "deactivations": {"projects": [{"external_id": "…", "name": "…"}], "judges": []}
  }
  ```
  A specific list is used instead of `force: true` so a change in data between preview and apply can't widen what gets deactivated.
- [x] Dry runs return the same `changes`, including blocked deactivations, plus `judging_started` in the event summary.
- [x] Tests:
  - under the limit, no approval is needed
  - over the limit, the sync gets a 409
  - an approved list lets the sync through
  - a deactivation outside the approved list still gets a 409
  - after the first vote, nothing is deactivated, creates and updates still apply, and blocked records are reported

**Backend**
- [x] Add `allow_deactivate` to `GavelSyncRequestSerializer` and pass it through.
- [x] Add a `deactivation_blocked` record status (in Gavel but no longer sent, and judging has started).
- [x] Log 409s in `GavelSyncLog` as an error with the details.
- [x] Add a `GAVEL_PUBLIC_URL` setting, the address of Gavel that browsers can reach, and return `gavel_admin_url` in the status response. `GAVEL_URL` is the address the backend uses, which may be `localhost`. The public URL isn't secret, but keep it on the backend so the frontend has no `VITE_GAVEL_*` variables.

**Frontend**
- [x] Before judging starts: the preview marks `removed` rows. **Apply these changes** sends their IDs as `allow_deactivate`. On a 409, show a confirmation modal listing the records. Confirming retries with those IDs.
- [x] After judging starts: a banner says "Judging has started, so sync won't disable anything". `deactivation_blocked` rows say "disable in Gavel's admin if this should be removed", with a link to `gavel_admin_url`.

Notes from implementing it:
- The limit counts projects and judges together. Records that are already inactive or locked don't count.
- The 409 also returns `limit`. Approvals only matter over the limit, and dry runs are never refused.
- Gavel's 409 already went through `_logged`, so it's stored as an error with Gavel's message (for example "Sync would deactivate 7 projects (limit 5)").
- The frontend always sends the preview's `removed` IDs as `allow_deactivate`. The confirmation dialog only appears if Gavel reports more than that.
- `manage.py sync_gavel --allow-deactivations` approves what a dry run reports. Without the flag, the 409 lists the records.
- Gavel needs deploying first: the backend now requires `judging_started` and `deactivation_blocked` in Gavel's responses.

## Phase 6 — Invite tracking (P8)

**Gavel**
- [x] Add columns to `Annotator` through `gavel/migrations.py`:
  - `invite_status`: `pending` / `queued` / `sent` / `failed`
  - `invite_sent_at`
  - `invite_error`
- [x] Change `send_emails` to take annotator IDs. It builds each email and records `sent`, or `failed` with the SMTP error, per judge.
- [x] Rename `invites_sent` to `invites_queued` in the sync response.
- [x] Dry runs list who would get an invite. Judge `changes` entries get `will_invite: true`.
- [x] When sync changes a judge's email, give them a new `secret` and set `invite_status` back to `pending`. The old link stops working, since it may have gone to the wrong address. The judges table shows them as unsent, so organizers can resend.
- [x] New endpoint `POST /api/events/<id>/invites`, with a Pydantic body `{external_ids: list[str]} | {only: "unsent"}`. It returns who was queued.
- [x] The event summary adds:
  - invite counts by status
  - `email_worker: {up, queued}`, where `up` comes from `celery.control.ping(timeout=1)` and `queued` from the length of the Redis `celery` list
- [x] Tests:
  - the task updates each judge's status
  - a failed send records the error
  - resend only queues the judges it should
  - dry runs never queue anything
  - an email change gives the judge a new secret, the old link no longer logs in, and `invite_status` goes back to `pending`

**Backend**
- [x] Add `invite_status` to judge `records` (Phase 4).
- [x] `POST /events/{id}/gavel-invites`, gated by the gavel role, passes through to Gavel's endpoint, with a serializer and schema.
- [x] Add `email_worker` to the summary serializer.

**Frontend**
- [x] The judges table shows each judge's invite status, with **Resend** on failed or pending judges and **Send to all unsent**.
- [x] A warning banner when `email_worker.up` is false and invites are queued.

Notes from implementing it:
- **An extra `unknown` status.** The migration gives existing judges `unknown`, since they may have been invited before tracking. "Send to unsent" (pending or failed) skips them, but they can be resent one at a time.
- **The worker builds no emails.** The request builds them (links need the request's host or `server_name`) and passes `(annotator_id, to, subject, body)` to `send_emails`. That task still accepts the old 3-tuples, for the admin pages' plain emails. Results for a judge whose email changed after queueing are dropped.
- **Judges are committed as `queued` before the task is queued,** so a fast worker's `sent` can't be overwritten. If the broker is down, they're marked `failed`.
- **The judge's session is checked too.** Changing the secret alone wouldn't log out someone already using the old link, so login now stores the secret and the session must match it. Sessions from before this are still accepted.
- **Judge `changes` entries include `invite` (status, sent_at, error),** which is where `records` gets `invite_status`.
- **`email_worker` is only checked on `GET /api/events/<id>`** (the ping waits up to a second). Its `queued` counts send tasks, not emails, so the banner uses the judges' `queued` count.
- **Not logged:** invites aren't stored in `GavelSyncLog`. Adding an action needs a migration, and each judge's status already shows on the page.
- **The preview doesn't use `will_invite`:** the backend still forces `send_invites` off for dry runs. Direct API callers can use it.
- **No resend for a judge whose email is changing.** Gavel still has the old address until the sync, so their row says to sync first.

## Phase 7 — Open and close judging per event, and archive (P9)

Independent of Phases 4–6.

**Gavel**
- [x] Add `Event.closed` and `Event.archived`. Archiving is always done by hand, never automatically when a new event is synced.
- [x] `requires_open`, `index` and `vote` check the judge's own event. Judges with no event keep using the global setting.
- [x] `login` refuses judges whose event is archived and shows a clear message.
- [x] Add per-event open, close and archive controls to the admin Events panel.
- [x] API: `POST /api/events/<id>/state` with a Pydantic body `{closed?, archived?}`. The event summary includes both flags.
- [x] Tests:
  - closing one event doesn't affect another
  - an archived event's links can't log in
  - judges with no event follow the global setting

**Backend / Frontend**
- [x] Pass the endpoint through, gated by the gavel role (`@keycloak_roles([KeycloakRoles.GAVEL])`). Show the state on the sync page with Open, Close and Archive buttons.

Notes from implementing it:
- **New events start closed,** so judges with early links can't vote until an organizer opens judging. The migration leaves existing events open, so nothing changes for them at deploy.
- **The global "Closed" setting still closes every event.** Judges with no event follow it alone.
- **Opening judging sets `opened_at`,** and `judging_started` is true once it's set (Phase 5's guard), even if judging is closed again later.
- **Archiving also closes judging,** so unarchiving doesn't reopen it by surprise. An archived event can't be opened, synced or sent invites (409 `event_archived`) until it's unarchived.
- **Archived links:** logging in with one shows `archived_message`. A judge already logged in sees it too.
- **State changes aren't logged in `GavelSyncLog`,** for the same reason invites aren't: it would need a migration.

## Phase 8 — Smaller fixes (P10, P12)

- [x] **P10:** `/api/decisions.csv` accepts `?event=` and filters by the judge's `event_id`. The admin page's vote counts follow the admin's selected event.
- [ ] **P12 (optional):** a one-time adopt endpoint matching judges by email and projects by name within an event, which fills in `external_id`. Return the matches for review before saving. Only build this if an existing CSV event needs to move to sync. *Not built: no event needs it yet.*

Notes from implementing it:
- Votes are scoped by the event of the judge who cast them. "Not in an event" shows votes from judges with no event.
- The admin's Stats section links to the votes CSV for the event being viewed.

## Documentation — update the READMEs (P14)

Do this alongside Phase 1, then keep it current as each phase lands.

**Gavel `README.md` / `runbook.md`**
- [x] `sync_api_token` must match the backend's `GAVEL_SYNC_TOKEN`. Note that it may contain `$`, so quote it in shell exports.
- [x] Set `server_name` to an address judges can reach. Emailed links use the request host, so links from invites sent during a sync otherwise point at whatever host the backend used, such as `localhost`.
- [x] Invites need a Celery worker: `uv run celery -A gavel:celery worker --loglevel=info`. Without one, invites sit in Redis and no error appears. Clear old test tasks with `uv run celery -A gavel:celery purge -f`.
- [x] `docker compose up` only starts Postgres and Redis. The web app and the worker run separately.
- [x] Use `uv` with `pyproject.toml`, matching how the backend works.

**Backend `README.md` / `.env.example`**
- [x] `GAVEL_URL`: use `http://localhost:8080` when Gavel runs on the same machine. A LAN IP goes stale when the network changes, so `GET /gavel-sync` times out after `GAVEL_SYNC_TIMEOUT` and returns a 502.
- [x] `GAVEL_SYNC_TOKEN` and `GAVEL_SYNC_TIMEOUT`.
- [x] The `gavel:<EVENT_YEAR>` Keycloak role gives access to the sync endpoints (Phase 3).

**Frontend `README.md` / `.env.example`**
- [x] `VITE_IS_GAVEL_SYNC_ENABLED` turns the feature on. Users also need the `gavel` role.
- [x] Never put Gavel's URL or token in `VITE_*` variables: Vite builds any referenced `VITE_*` value into the browser bundle. The frontend only talks to the backend. Remove `VITE_GAVEL_URL` and `VITE_GAVEL_SYNC_TOKEN` from `.env.local`.
- [x] Remove `VITE_GAVEL_SYNC_MOCK` once Phase 2 deletes the mock.

## Decisions

Settled 2026-12-26.

1. **Gavel role:** the `gavel` role alone grants Gavel features, and admin doesn't include it (Phase 3). Revised 2026-12-29 from "an add-on to admin that needs both".
2. **Deactivation guard:** a fixed count (`sync_max_deactivations`). Sync never deactivates once judging has started (Phase 5).
3. **Preview:** runs automatically when the page loads (Phase 4).
4. **Judge links:** link to `/admin/rsvp/judges?search=<email>` if that's a small change, which it looks like it is. Otherwise judge rows get no link and only project rows link to their teams (Phase 4).
5. **Email change:** give the judge a new secret (Phase 6).
6. **Invites:** keep Celery (Phase 6).
7. **Archiving:** always by hand (Phase 7).
8. **Gavel test database:** SQLite (Phase 1).

## Suggested PR breakdown

| PR | Repos | Contents |
|---|---|---|
| 1 | gavel, docs | pytest setup, Pydantic schemas, preview fix, event-ID tests, Gavel README |
| 2 | backend, docs | force `send_invites` off on dry runs, typed serializers, error passthrough, schema, backend README |
| 3 | frontend, docs | regenerate types, move to generated hooks, delete `gavel.ts` and the mock, frontend README |
| 4 | backend, frontend, Keycloak | gavel role, `/admin/judging-sync` tile, remove from nav |
| 5 | gavel → backend → frontend | per-record changes and the informative preview |
| 6 | gavel → backend → frontend | deactivation guard |
| 7 | gavel → backend → frontend | per-event open, close and archive |
| 8 | gavel → backend → frontend | invite tracking, resend and worker health |
| 9 | all | Phase 8 items as needed |
