[![status-badge](https://ci.codeberg.org/api/badges/12758/status.svg)](https://ci.codeberg.org/repos/12758)

# Infrastructure for Reality Hack 2024

## Setup

Set up `.env` file (local and cloud):

```shell
cp .env.example .env
```

Modify the contents of the `.env` file to match KeyCloak configuration information.

### Local

#### Basic setup

Dependencies are managed with [uv](https://docs.astral.sh/uv/) (see `AGENTS.md`).

```shell
uv venv
uv pip install -r requirements.txt
uv run python manage.py migrate
```

#### Run supporting services (Postgres, Keycloak, Redis)

```shell
docker compose up
```

To destroy the volumes:

```shell
docker compose down -v
```

#### Create fake test data

```shell
./manage.py setup_test_data
```

#### Get API schema spec

```shell
./manage.py spectacular --file schema.yml
```

#### Run tests

```shell
./test
```

##### Show test coverage via CLI

```shell
coverage report --show-missing
```

##### Render test coverage via HTML

```shell
coverage html
```

#### Run server

```shell
./runserver
```

#### Gavel judging sync

The admin Judging Sync page pushes an event's projects and judges to
Gavel through this backend (`infrastructure/services/gavel_sync.py`).
Set these in `.env`:

| Variable | Default | Notes |
|---|---|---|
| `GAVEL_URL` | — | Where the backend reaches Gavel. When Gavel runs on the same machine, use `http://localhost:8080`: a LAN IP stops working when your network changes, and requests then time out. |
| `GAVEL_SYNC_TOKEN` | — | Must match Gavel's `sync_api_token`. If it contains `$`, quote it in shell exports. |
| `GAVEL_SYNC_TIMEOUT` | `30` | Seconds to wait for a sync or clear. |
| `GAVEL_STATUS_TIMEOUT` | `5` | Seconds to wait for the status shown when the page loads, so it fails fast when Gavel is down. |
| `GAVEL_PUBLIC_URL` | — | Gavel's address as browsers reach it, for links to its admin page. Optional; without it the page shows no links. |

The Gavel endpoints need the `gavel` Keycloak client role
(`gavel:<EVENT_YEAR>`, `KeycloakRoles.GAVEL`). Admin alone doesn't include it,
so assign it to the people who run judging before deploying, or they lose
access.

Without `GAVEL_URL` and `GAVEL_SYNC_TOKEN`, the Gavel endpoints return 503.
Gavel's request errors (400, 404, 409) are passed through with its `code` and
`details`; other Gavel failures become a 502. See Gavel's `runbook.md` for its
side of the setup, including the Celery worker that sends invite emails.

Sync results include `records`: Gavel's per-record `changes`, joined with
RH.world projects, teams and attendees (`build_records`). Deploy Gavel first.
A Gavel without per-record changes still works, but the response then has no
`records`, and the page falls back to listing only the skipped projects.

Gavel guards deactivations (see its `runbook.md`). Before judging starts, a sync
that would disable more than `sync_max_deactivations` records needs each one
approved in `allow_deactivate`, or it gets a 409
(`deactivation_confirmation_required`). The page approves what its preview
showed. `manage.py sync_gavel --allow-deactivations` approves what a dry run
reports. Once judging has started, syncs don't disable anything.

`POST /events/{id}/gavel-invites` has Gavel email login links, either to
specific judges (`{"external_ids": [...]}`) or to every judge not yet sent one
(`{"only": "unsent"}`). Each judge's invite status is in the sync `records`.
The status response's `gavel.email_worker` says whether Gavel's email worker is
running.

`POST /events/{id}/gavel-state` opens or closes judging for the event
(`{"closed": false}` / `{"closed": true}`), or archives it (`{"archived": true}`),
which stops its login links working. New events start closed in Gavel, so
someone has to open judging before judges can vote.

## Deployment (Fly.io)

The backend runs on Fly.io, built from `Dockerfile.fly`:

- `fly.toml`: dev app (`realityhack-world-backend`)
- `fly.production.toml`: production app (`realityhack-world-backend-production`)

Each app runs two processes: `app` (daphne serving the ASGI app on port 8000) and
`worker` (Huey). Migrations run automatically as the release command. Fly's proxy
terminates TLS, and `[[statics]]` serves `/static/` from the `collectstatic` output,
so no reverse proxy (nginx) is needed.

```shell
fly deploy                                # dev
fly deploy -c fly.production.toml         # production
```
