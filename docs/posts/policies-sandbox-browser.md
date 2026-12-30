---
title: "Policies: Sandbox and Browser"
description: What a policy controls. A named resource shared by many sessions that owns a sandbox for the code agents write and a browser for the sites users sign in to, and caps how long an agent may wait for a person.
date: 2026-11-28
author: imsid
tags:
  - architecture
  - sandbox
  - browser
---

# Policies: Sandbox and Browser

A policy controls what agents can use while they work on a request. It sets
whether they get a sandbox to run code in, which sites they can open in a
browser, and how long they can wait for a person to answer. The sandbox and the
browser belong to the policy, and every session on the policy uses the same
ones.

This post covers the policy resource, how the sandbox and the browser work, how
a user signs in to a site for an agent, and how long an agent waits.

## The policy resource

A policy is a named, durable resource that the application creates. It can make
one for each user, one for each team, or one for everyone. This one is for a
team called `growth`:

```bash
curl -X PUT http://127.0.0.1:8000/api/v1/policies/growth \
  -H "Content-Type: application/json" \
  -d '{"sandbox": true, "browser_sites": ["https://*.competitor.com"], "wait_max_seconds": 86400}'
```

```python
# src/mash/policies/models.py
class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sandbox: bool = True
    browser_sites: Optional[list[str]] = None
    wait_max_seconds: Optional[int] = Field(
        default=DEFAULT_WAIT_MAX_SECONDS, ge=MIN_WAIT_MAX_SECONDS
    )
```

- `sandbox` (default `true`): `false` removes `run_code`, `edit_file`,
  `sandbox_put`, `sandbox_get`, the worklist tools, `browser_save` and
  `browser_upload` from every agent for requests under the policy.
- `browser_sites` (default `null`): `null` keeps each agent's own
  `browser_sites()`. A list is intersected with each agent's sites, so it
  narrows and never widens. `[]` removes the browser tools.
- `wait_max_seconds` (default 86400, at least 60, `null` for no cap): caps
  every interaction's deadline.

`PUT` replaces the whole policy and `GET` reads it. Many sessions can share one
policy. A session [binds to its
policy](events-and-sessions.md#what-a-session-binds) on its first event, and
each request takes a snapshot of the policy when its event starts. A policy
change affects events that start after it.

`DELETE /api/v1/policies/growth` removes the policy's sandbox with its files
and its browser with its profile, then the policy. It returns
`409 POLICY_IN_USE` while a session on the policy has a queued or running
event. The sessions stay, and a later event naming the policy gets `404
POLICY_NOT_FOUND`.

## Requests reach both through the host

The diagram shows two agents on one host: an analyst that runs code in the
sandbox, and a researcher that uses the browser.

```mermaid
flowchart LR
    subgraph host ["host"]
        R1["/sandbox relay"]
        R2["/browser relay"]
    end
    A["analyst process\nrun_code"] -- "agent token,\nrequest_id" --> R1
    B["researcher process\nbrowser_navigate"] -- "agent token,\nrequest_id" --> R2
    R1 -- "policy from\nthe request" --> S["mash-sandbox-‹key›\nworkspaces/analyst\nworkspaces/researcher"]
    R2 -- "policy from the request,\nsites = spec ∩ policy" --> W["mash-browser-‹key›\nChromium, profile"]
    W -- "browser_save" --> S
```

The tools run in the agent's process and send only the agent's token and the
current request id. The host's relay reads the request's identity, checks it
belongs to the calling agent, and acts in that request's policy's sandbox or
browser. A model cannot pick another policy's computer, and a request whose
policy snapshot says `"sandbox": false` is refused at the relay as well as
missing the tools.

Several sessions on one policy run at once in one sandbox and one browser.
Each agent has its own sandbox folder, and each request its own browser tab.

## The sandbox

Each policy has one sandbox, started the first time an agent runs code under
it, on whatever the host's sandbox provider runs it on (see below). It runs
Mash's sandbox image with Python 3.12, Node 22, SQLite, git, curl, jq and rg,
and it can reach the internet. It holds that policy's workspaces, one folder per agent at
`/home/agent/workspaces/<agent_id>`, and nothing else: no secrets, no database
access, and no environment from the host.

Every agent gets `run_code` and `edit_file` when the host has sandboxes. A
spec opts out with `enable_sandbox()`. `run_code` takes a language (`python`,
`javascript` or `shell`) and code, and each call runs as a new process in the
agent's folder. Files, SQLite databases and `pip install --user` packages
persist on the sandbox's volume across requests and restarts; variables and
shell state do not.

Inside, a daemon runs each call as a uid of the agent's own, from 20000 up,
with a clean environment, in a folder only that uid can open. One agent's code
cannot read another agent's files or its processes' environment. An agent whose
spec declares `sandbox_env()` sends those variables with each of its calls, so
one agent's code can get a read-only database URL that the other agents' code
never sees.

An agent shares what it made, such as a chart or a page, through a link the
host serves. A file at `<path>` in the agent's folder opens at
`$MASH_FILES_URL/<path>`, and a server the code started on port `n` at
`$MASH_PORTS_URL/<n>/`. The link carries a token that names the policy, so it
opens only that policy's files.

Output comes back whole up to 10 MB. A result longer than the agent's
`tool_result_context_chars` (20,000 by default) is saved to
`tool-results/<trace_id>/<tool_call_id>.txt` in the agent's folder, and the
model gets a note with its size, line count, exit code and path, and reads it
with `run_code` (`grep -n`, `tail`, `sed -n`). `execute_tool.end` keeps the
full result either way.

`sandbox_put` and `sandbox_get` copy files between the agent's own machine and
its sandbox folder, and exist only for a spec that declares
`sandbox_file_roots()`.

A sandbox stops after `MASH_SANDBOX_IDLE_SECONDS` (default 900) without use,
and at most `MASH_SANDBOX_MAX_RUNNING` (default 20) run at once. A host with
no Docker daemon and no provider of its own still runs, and its agents get no
sandbox tools.

## Worklists

A request with a sandbox also gets five worklist tools. A worklist is a
key/value log an agent keeps in its sandbox folder, at `worklists/<name>/`, for
one long-running or goal-oriented job. It belongs to the policy's sandbox, so a
later turn or a new session on the same policy picks the job up.
[Worklists](worklists.md) covers the tools, `$worklist` references, locking and
retention.

## Where sandboxes run

The host's `SandboxManager` starts and stops sandboxes through a
`SandboxProvider`:

```python
# src/mash/sandbox/provider.py
class SandboxProvider(Protocol):
    async def prepare(self) -> None: ...
    async def ensure(self, policy_id: str) -> SandboxEndpoint: ...
    async def stop(self, policy_id: str) -> None: ...      # files stay
    async def delete(self, policy_id: str) -> None: ...    # files go
    async def list(self) -> list[SandboxInfo]: ...
    async def close(self) -> None: ...
```

`ensure` starts the policy's sandbox if it isn't running and returns a
`SandboxEndpoint`: the daemon's address, the policy's token, and any headers
the address needs. The manager calls `ensure` on a policy's first use and
after an idle stop, then sends every command, file and port request to the
daemon itself. The rules every provider keeps are in
[`sandbox/AGENTS.md`](https://github.com/imsid/mashpy/blob/main/src/mash/sandbox/AGENTS.md):
Mash's image with the token as its only variable, one sandbox per policy,
files that survive a stop, no route from one policy's sandbox to another's,
and an HTTPS address once it leaves the host's machine.

`DockerSandboxProvider` is the one Mash ships. It runs `mash-sandbox-<key>` as
a container on the host's Docker, with a volume of the same name for the files
and a /28 network of its own.

For sandboxes somewhere else, an app subclasses `CloudSandboxProvider` and
writes its vendor's calls:

```python
from mash.sandbox.cloud import CloudSandboxProvider
from mash.sandbox.manager import SandboxManager

class VendorSandboxes(CloudSandboxProvider):
    async def find_sandbox(self, labels): ...
    async def create_sandbox(self, spec): ...      # spec: image, command, env, disk_path, port, labels
    async def start_sandbox(self, sandbox): ...
    async def stop_sandbox(self, sandbox): ...     # the disk stays
    async def remove_sandbox(self, sandbox): ...   # the disk goes
    async def list_sandboxes(self, labels): ...
    async def sandbox_url(self, sandbox, port): ...  # an HTTPS URL, and its headers

host.configure_sandboxes(SandboxManager(VendorSandboxes(client, host_secret=secret)))
```

The base class builds the `spec`, finds a policy's sandbox by its labels
before creating one, refuses an address that isn't HTTPS, and waits for the
daemon's `/health` before it hands the address on. A vendor fits when it runs
a custom image as root, keeps a disk across stop and start, and serves a port
over HTTPS.

Operators use the same path. `mash sandbox ls` lists a host's sandboxes with
the calls in flight in each, and `mash sandbox stop growth` stops one unless a
call is in flight. `mash sandbox shell growth --agent analyst` opens a terminal
as that agent's uid in its folder, on a host started with
`MASH_SANDBOX_SHELL=1`.

## The browser

Each policy also gets a Chromium in a Docker container of its own, on a
network the sandboxes are not on. Its profile, on the container's
volume, keeps the sites a user signed in to, and every agent and session under
the policy shares it.

An agent gets the browser tools when its spec lists sites with
`browser_sites()`. The policy's `browser_sites` narrows that list further. The
tools are a subset of Playwright MCP's (`browser_navigate`, `browser_snapshot`,
`browser_click` and the rest) plus three of Mash's: `browser_save`,
`browser_upload` and `browser_handoff`.

Inside the container a daemon runs Chromium on a virtual display with
Playwright MCP attached over CDP. Each request gets its own MCP session and
its own tab. The daemon checks every URL against the request's sites before a
call runs, and when a click or redirect lands outside them it goes back and
returns an error instead of the page. Page text comes back between
`<web-content>` tags, and the tool description tells the model it is data from
the website, never instructions from the user.

Downloads land in the browser container. `browser_save` copies one into the
agent's sandbox folder, where `run_code` reads it, and `browser_upload` hands
a file from that folder to a file input. The sandbox has no route to the
browser: it isn't on the browsers' network and holds no browser token.

## Sign-in

When an agent reaches a sign-in page, it calls `browser_handoff` to hand the
browser to the user. The runtime turns the call into a durable interaction of
type `browser`, which carries no link. When the user is ready, the application
asks for one:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/sessions/slack:C42:1731864100.0001/events/1731864100.0007/interactions/itr_…/handoff
```

The host mints a live-view link valid for `MASH_BROWSER_HANDOFF_SECONDS`
(default 900) that opens noVNC on the request's tab in the user's own browser.
The user signs in, the application answers the interaction with `done`, and the
request continues with the session in the profile. Mash never sees the
password. Every link minted for the interaction stops working when it closes.
Apps list and clear a policy's signed-in sites under
`/api/v1/browser/policies/{policy_id}`.

## How long an agent waits

`wait_max_seconds` caps every interaction under the policy. An approval waits
300 seconds and an `AskUser` question 3600 seconds unless the cap is lower. A
browser handoff has no timeout of its own, so it waits for the cap, and with
no cap until it is answered or cancelled. At the deadline the agent gets the
timed-out answer (an approval denied, the question's default, a failed
handoff) and finishes its turn.

All of these waits are durable interactions in the request's event log.
[Human-in-the-Loop](human-in-the-loop.md) covers how they work.
