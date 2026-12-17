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
