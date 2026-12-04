---
title: "Lesson 2: Deploy the Host"
description: Package the organizer app in a Docker image, run it as a Mash host next to Postgres with Docker Compose, and connect the mash CLI.
date: 2026-12-03
author: imsid
tags:
  - course
  - deploy
---

# Lesson 2: Deploy the Host

The host from [Lesson 1](agent-spec.md) needs two things to run: Postgres,
where Mash keeps sessions, events and every request's log, and a process that
serves the host's API. This lesson runs both with Docker Compose and connects
the `mash` CLI to the host.

```text
 mash CLI ──HTTP :8000──► host container
                            mash host serve --host-app organizer.spec:build_host
                            ├── companion
                            └── organizer   (agent process, runs your tools)
                                  │
                                  ▼
                            /data/downloads  ◄── ./downloads mounted from your machine
                            │
                            ▼
                          postgres container
```

## Secrets

Create `.env` in the project folder. Docker Compose reads it to fill in the
compose file, and the CLI reads it when you run `mash` from this folder.

```bash
GEMINI_API_KEY=...
MASH_HOST_SECRET=...   # openssl rand -hex 32
MASH_API_KEY=...       # openssl rand -hex 32
```

- `GEMINI_API_KEY` is the key `GeminiProvider` reads. The companion uses
  it too, to pick an agent for each message.
- `MASH_HOST_SECRET` is the secret the host derives its agents' tokens from.
  Keep it the same across restarts.
- `MASH_API_KEY` is the key every client sends to the host's API, the CLI
  included.

## The image

The image installs your app, mashpy with it, and starts the host:

```dockerfile
# Dockerfile
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 MASH_DATA_DIR=/var/lib/mash \
    MASH_API_HOST=0.0.0.0 MASH_API_PORT=8000

RUN useradd --create-home --shell /bin/bash mash \
    && mkdir -p /var/lib/mash && chown mash:mash /var/lib/mash

WORKDIR /opt/app
COPY . .
RUN pip install .

USER mash
CMD ["sh", "-c", "mash host serve --host-app \"$MASH_HOST_APP\" --host \"$MASH_API_HOST\" --port \"$MASH_API_PORT\""]
```

Keep the secrets and the demo folder out of the image:

```text
# .dockerignore
.env
.venv
downloads
```

## Starting the host

`mash host serve` is the command that runs a host. `--host-app` names the
function that builds it, as `module:function`, so here it is
`organizer.spec:build_host`. The command:

1. imports `build_host()` and builds the host,
2. connects to Postgres at `MASH_DATABASE_URL` and creates its tables on first
   start,
3. starts one child process per agent, the companion and `organizer`, each
   serving its agent on a localhost port inside the container,
4. serves the host's API on `--host` and `--port`.

Your tools run in the `organizer` process. It inherits the host's
environment, so it sees `GEMINI_API_KEY` and `ORGANIZER_DOWNLOADS`.
`MASH_HOST_SECRET` and `MASH_API_KEY` stay with the host.

The image's `CMD` runs this command with `MASH_HOST_APP` from the compose file.

## Compose

```yaml
# docker-compose.yml
services:
  postgres:
    image: postgres:17-alpine
    environment:
      POSTGRES_DB: mash
      POSTGRES_USER: mash
      POSTGRES_PASSWORD: mash
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD", "pg_isready", "-U", "mash"]
      interval: 3s
      retries: 5

  host:
    build: .
    environment:
      MASH_HOST_APP: organizer.spec:build_host
      MASH_DATABASE_URL: postgresql://mash:mash@postgres:5432/mash
      MASH_HOST_SECRET: ${MASH_HOST_SECRET:?set MASH_HOST_SECRET}
      MASH_API_KEY: ${MASH_API_KEY:?set MASH_API_KEY}
      GEMINI_API_KEY: ${GEMINI_API_KEY:?set GEMINI_API_KEY}
      ORGANIZER_DOWNLOADS: /data/downloads
    volumes:
      - ./downloads:/data/downloads
    ports:
      - "127.0.0.1:8000:8000"
    depends_on:
      postgres:
        condition: service_healthy

volumes:
  pgdata:
```

The `./downloads:/data/downloads` mount is how the agent reaches your demo
folder. The tools read `ORGANIZER_DOWNLOADS`, which names the mount point, and
every move the agent makes shows up in `./downloads` on your machine.

The container runs as the `mash` user, which has uid 1000. Docker Desktop on
macOS and Windows lets it write to the mount. On Linux, the folder must be
writable by uid 1000; if your own uid is different, run
`chmod -R a+rwX downloads`.

The host container gets no Docker socket, so the host runs without sandboxes.
That matches the spec, which turned the sandbox off.

Build and start it:

```bash
docker compose up -d --build
docker compose logs -f host
```

The log shows the host building, the two agent processes starting, and the
API listening on port 8000. Stop following it with Ctrl-C; the host keeps
running.

## Connect the CLI

Install the CLI:

```bash
uv tool install mashpy
```

Every message to a host acts for an **app** under a **policy**. The app groups
the sessions of one product or one user; here it is `organizer`. The policy
says what agents may use for those requests, such as a sandbox or a browser.
`organizer` uses neither, so an empty policy is enough. Run these from the
project folder, so the CLI picks up `MASH_API_KEY` from `.env`:

```bash
echo '{}' | mash policy put me --file - --api-base-url http://127.0.0.1:8000
mash connect --api-base-url http://127.0.0.1:8000 --app-id organizer --policy-id me
```

`mash connect` checks the host is reachable and saves the URL, the key, the app
and the policy, so later commands need no flags. Check what the host serves:

```bash
mash status
mash browse
```

`mash browse` lists `Organizer` with the description and capabilities from its
`AgentMetadata`. That is what the companion reads when it routes a message.

## Restarting and tearing down

After you change the spec, the tools or the skill, rebuild and restart the
host:

```bash
docker compose up -d --build host
```

Sessions and request logs stay in the `pgdata` volume across restarts.
`docker compose down` stops both containers and keeps the volume;
`docker compose down -v` deletes it too.

The host is running and the CLI is connected. The [next lesson](cli-and-repl.md)
talks to the agent.
