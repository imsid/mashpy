---
title: "Course: Build an Agent Harness"
description: A three-lesson course that builds a file-organizing agent with Mash, deploys it with Docker and Postgres, and drives it from the CLI.
date: 2026-12-03
author: imsid
tags:
  - course
  - guide
---

# Course: Build an Agent Harness

An agent harness is the code around a model that lets it act. The harness
calls the model in a loop. On each turn the model either calls one of the
tools the harness offers or replies to the user, and the harness runs the
tool and passes the result back. Two agents built on the same harness differ
mostly in their prompt and their tools.

In this course you write one agent by hand: `organizer`, which tidies a
Downloads folder. It can list the files in the folder and move them, and every
move waits for you to approve it. Its folder rules live in a skill it loads
when it starts organizing. You then deploy it as a Mash host in Docker with
Postgres, connect the `mash` CLI to it, and use the REPL to run it, come back
to old sessions and read what happened in a request.

## Lessons

1. [Write the agent spec](agent-spec.md): the prompt, two tools (one of them
   needs approval), a skill, the model provider, and the host that holds the
   agent.
2. [Deploy the host](deploy.md): a Docker image for the app, Postgres and the
   host in Docker Compose, starting the host, and connecting the CLI.
3. [Use the CLI and REPL](cli-and-repl.md): a conversation with approvals,
   sessions, and reading a request's trace.

## What you need

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Docker with Compose
- A Gemini API key (`GEMINI_API_KEY`)

## The finished project

```text
organizer/
├── pyproject.toml
├── Dockerfile
├── .dockerignore
├── docker-compose.yml
├── .env
├── downloads/                  the demo folder the agent organizes
└── organizer/
    ├── __init__.py
    ├── tools.py                list_files and move_file
    ├── spec.py                 the agent spec and build_host()
    └── skills/
        └── organize-downloads/
            └── SKILL.md        the folder rules
```

The agent works on `downloads/`, a folder of sample files you create in the
first lesson, so nothing on your machine moves while you learn.
