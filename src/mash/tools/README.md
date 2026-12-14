# Tools

`src/mash/tools` contains the built-in tools exposed to Mash agents.

## What This Package Does
- Defines the base tool contract and registration surface.
- Houses built-in tools such as the sandbox tools, MCP-backed tools and the board tools.
- Provides runtime-facing helpers so tool execution can stay consistent across hosted agents.

## Main Components
- `base.py`: tool interface and shared behavior. A `ToolResult` may carry
  `images` (`ToolImage`: media type and base64 data), such as a screenshot;
  the runtime passes them to the model with the text, and each provider
  adapter maps them to its API. A request's context keeps the three most
  recent images; older ones become a note.
- `registry.py`: registration and lookup of enabled tools.
- `sandbox.py`: the sandbox tools. They run nothing locally: each call goes to
  the host's `/sandbox` relay with the agent's token and the request id, and
  the host acts in the sandbox of the request's user, in
  `/home/agent/workspaces/<agent_id>` (see `mash.sandbox`).
  - `run_code(language, code, timeout=60)`: `python`, `javascript` or `shell`. `timeout` is at most 1800 seconds.
    The code goes as stdin to a command that writes it to
    `.mash/runs/<uuid>.<ext>` as the agent's uid, runs it with `python3`,
    `node` or `bash`, and deletes it. Each call is a new process; files persist.
    The description lists what Mash's sandbox image holds and how results reach
    the user (`$MASH_FILES_URL`, `$MASH_PORTS_URL`); keep it in step with
    `Dockerfile.sandbox`. The spec's `sandbox_env()` variables
    (`SandboxVariable`) go with each call as `env`; the description names them
    with their descriptions, never their values, and `check_sandbox_env`
    refuses names the relay would.
  - `edit_file(path, old_text, new_text)`: reads the file through
    `/sandbox/files`, replaces `old_text`, which must appear exactly once, with
    `new_text`, and writes it back; with `old_text` empty it creates a file
    that does not exist yet. A missing match, more than one match, or a file
    that is not UTF-8 fails with a reason and leaves the file as it was.
  - `sandbox_put(src, dest)` / `sandbox_get(src, dest)`: copy one file (up to
    100 MB) between the agent process's machine and the folder through
    `/sandbox/files`. They exist only with file roots (`FileRoots`, from the
    spec's `sandbox_file_roots()`): the path on the agent's machine must
    resolve, symlinks followed, to a regular file inside a root, and `/proc`,
    `/sys` and `/dev` are refused even inside one. Reads and writes open the
    file with `O_NOFOLLOW` and check it with `fstat`. The descriptions name the
    roots.
  The runtime registers `run_code` for every agent when the host has
  sandboxes, and the file tools when the spec also declares roots, unless the
  spec's `enable_sandbox()` returns False. A spec that registers a tool with
  one of the three names then fails to start.
- `worklist.py`: worklists, a key/value log a model keeps for one long-running
  or goal-oriented job. Each is a folder `worklists/<name>/` in the agent's
  sandbox folder with `manifest.json` (name, goal, agent, app, policy,
  session, request, `created_ts`, `updated_ts`) and `log.jsonl`, one
  `{"key", "value", "updated_ts"}` line per write; a key's current value is
  its last line, and a null value removes it. Mash gives keys and values no
  meaning.
  - `worklist_create(name, goal)`, `worklist_put(name, entries)`,
    `worklist_get(name, keys?, prefix?, limit?, offset?, keys_only?)`,
    `worklist_list()`,
    `worklist_remove(name)`. Each runs one fixed Python script through
    `/sandbox/exec`, as the agent's user in its folder. A put holds a `flock`
    on the worklist's `.lock`, so puts from two requests never interleave, and
    rewrites the log with only its live keys once it has at least 100 lines
    and more than four times as many lines as live keys. Every call first
    deletes the agent's worklists untouched for the spec's
    `worklist_retention_days()` (30 by default).
  - `worklist_get` returns at most `limit` entries (100 by default) from
    `offset`, sorted by key, with `total` matched and `next_offset` when more
    remain; `keys_only` returns the keys without values.
  - A tool argument `{"$worklist": {"name", "prefix", "limit"?, "offset"?}}`
    becomes the list of current values whose keys start with `prefix`, sorted
    by key, then cut by `offset` and `limit` (`worklist_values`, filled in by
    `refs.py`).
  The runtime registers the five tools per request, with the request's app
  and policy, when the request has a sandbox, and adds `WORKLIST_PROMPT` to
  that request's system prompt after the agent's own. A spec that registers a
  tool with one of these names fails to start on a host with sandboxes.
- `refs.py`: argument references. A top-level tool argument that is exactly
  `{"$worklist": {...}}` or `{"$file": "<path>"}` is replaced by the value it
  names: a worklist's values (above), or a file in the agent's sandbox folder,
  read through `/sandbox/files`. A `.json` file becomes its parsed value and a
  `.jsonl` file the list of its lines' values, blank lines skipped; other
  files, files over 4 MiB and JSON that does not parse are refused. The engine
  fills references in before it records the step on `chat.end`, so the
  approval, the preview, `execute_tool.start` and a recovered request see the
  values; the model's own message keeps the reference. A reference that cannot
  be filled is an error result for that call. The `run_code` description
  tells the model to hand files it built to tools this way.
- `preview.py`: the default one-line preview of a tool call (see Tool
  Previews).
- `browser.py`: the browser tools, for an agent whose spec lists sites
  (`browser_sites()`) on a host with browsers. They run nothing locally: each
  call goes to the host's `/browser` relay with the agent's token and the
  request id, and the host acts in the browser of the request's user, on the
  spec's sites (see `mash.browser`).
  - A subset of Playwright MCP's tools under their own names, with the schemas
    of the pinned version (`mash.browser.catalog`): navigate and go back, read
    the page as an accessibility tree with refs (`browser_snapshot`,
    `browser_find`), act by ref (click, hover, type, fill a form, select,
    press a key), dialogs, waits, tabs, screenshots, and clicks and scrolls by
    coordinates. Page JavaScript and raw file uploads are not relayed.
    Results carry the page between `<web-content>` tags, and every
    description tells the model that page text is data from the site.
  - `browser_save(download_id, path)`: copies a download into the agent's
    sandbox folder. `browser_upload(target, element, path)`: gives a file from
    that folder to the file chooser `target` opens.
  - `browser_handoff(reason)`: hands the browser to the user, for a sign-in, a
    security code or a captcha. The durable runtime intercepts it as a
    `browser` interaction with a live-view link; its `execute` only runs
    outside one, and fails. In a workflow request it fails at once.
  A spec that registers a tool with one of these names fails to start on a
  host with browsers.
- `mcp.py`: MCP-backed tool integration.
- `web_search.py`: web search providers (`web_search`/`web_fetch`), Parallel AI by default.
- `board.py`: `read_board(after, before, limit)` and `search_board(query)`. A request the companion routed gets both, over its own session, bound when its agent is built; neither takes a session id. `read_board` returns entries by number in full (`seq`, `agent_id`, `type`, `user_message`, `agent_response`): `after` and `before` are left out of the range, `limit` defaults to 20 and is at most 50, and with only `before` it returns the entries just before it. `search_board` returns each match's `seq`, `agent_id` and a snippet from the full-text indexes, best first, 10 by default and at most 25. Neither reads another request's event log.
- `ask_user.py`: `AskUser`, lets agents request information from the user mid-execution.
- `tool_results.py`: large tool results. On a request with a sandbox, a result longer than the agent's `AgentConfig.tool_result_context_chars` (default 20,000) is saved whole to `tool-results/<trace_id>/<tool_call_id>.txt` in the agent's sandbox folder, its path goes in the result's metadata as `saved_to`, and the model sees a note with the result's size, line count, exit code and path, and reads the file with `run_code`. `execute_tool.end` keeps the full result. Without a sandbox, or if the write fails, the model gets the whole result.
- `runtime.py`: the runtime tools `search_conversations` and
  `get_full_turn_message`. `search_conversations` takes scope `session`
  (this agent's turns in the current session, the default) or `app` (this
  agent's turns in every session of the request's app), and never reaches
  another app's turns; `get_full_turn_message` expands only a turn of the
  request's app.

## Tool Approval

Tools can declare `requires_approval = True` to gate execution behind user consent. When the runtime's workflow loop detects that a planned tool call targets a tool with this flag, it automatically emits a `request.interaction.create` event (type `approval`) and durably blocks until the host responds.

```python
class DeployTool:
    name = "deploy_service"
    requires_approval = True
    description = "Deploy a service to the target environment."
    parameters = { ... }

    async def execute(self, args):
        ...
```

If the user responds `"approve"`, the tool executes normally. If `"deny"` or `"skip"`, or the interaction times out, the tool call is skipped and the agent receives an error result indicating denial. Any other answer is refused with `400 INVALID_RESPONSE` and the interaction stays open.

The approval check is automatic — no additional wiring is needed beyond setting the attribute. The registry exposes `tools_requiring_approval(names)` for the runtime to query which tools in a planned step need consent.

The approval names each call by its preview (next section): `"Approve <preview>?"` for one call, or `"Approve these calls?"` and one `- <preview>` line per call. The interaction also carries `tool_calls`, a list of `{id, name, preview}` for the calls it asks about, so a client can show them or look up their full arguments in the step's `chat.end`.

## Tool Previews

Every tool call has one line, its preview, shown in the CLI while it runs and when it ends, in an approval and in traces. A tool may give its own by defining `preview(args) -> str` (on `FunctionTool`, the `preview` field). Write what the call will do, for example `"348 rows: Travel → Commute (Clipper 160, FasTrak 86, …)"`. `preview.py` holds the default for a tool without one, which also covers a preview that raises or returns nothing: the tool's name and first two arguments, with a list shown as `[n items]`, an object as `{…}` and text cut at 40 characters. `ToolRegistry.preview(name, args)` picks one and makes it a single line of at most 200 characters. `run_code` defines its own: `$ <first line>`.

The engine computes each call's preview after it fills in references, so a preview describes the real values. It stamps it on the call in `chat.end` (`tool_calls[i].preview`) and on `execute_tool.start` (`preview`). Clients read the stamped line and do not compute their own.

## AskUser

`AskUserTool` lets the agent ask the user a question and durably wait for their response. The runtime intercepts this tool at the workflow level and translates it into a durable interaction.

```python
from mash.tools.ask_user import AskUserTool

tools = ToolRegistry()
tools.register(AskUserTool())
```

### How It Works

AskUser is **not executed directly** by the agent's `execute()` method. Instead:

1. The agent calls `AskUser(question="...", options=[...])` as a normal tool invocation.
2. The workflow engine detects the AskUser tool call and **intercepts it before execution**.
3. The runtime creates a durable interaction (either `info` or `choice` type) and waits for the user's response.
4. The user's response is returned to the agent as a normal `ToolResult`.
5. The interaction state is persisted, so it survives runtime restarts.

This interception mechanism is essential because it allows AskUser to be durable—the agent can be paused, the runtime can restart, and the interaction will resume from where it left off.

### Interaction Types

The interaction type is determined automatically based on the `options` parameter:

- **No options** → `info` interaction: user provides free-form text response
- **With options** → `choice` interaction: user selects one or more options from the provided list

Examples:

```python
# Free-form text response (info interaction)
AskUser(question="Which database should we use?")

# Multiple choice (choice interaction)
AskUser(
    question="Which services should be deployed?",
    options=["auth", "billing", "notifications"]
)
```

### Tool Result Structure

When the user responds, the agent receives a `ToolResult` containing:

- **`content`**: the user's response (free-form text for `info`, selected option(s) for `choice`)
- **`metadata`**: includes:
  - `interaction_id`: unique identifier for tracking and debugging
  - `timed_out`: boolean flag indicating whether the interaction timed out

### Timeout Behavior

AskUser interactions have a default timeout of **1 hour** (3600 seconds). If the user does not respond within this window:

- The interaction completes with `timed_out = true`
- The `content` field will be empty or null
- The agent receives the timeout status in the tool result metadata

Agents should check the `timed_out` flag and handle gracefully:

```python
# Pseudocode: how an agent might handle a timeout
result = ask_user(question="Proceed?", options=["yes", "no"])
if result.metadata.get("timed_out"):
    # Use a default, ask again, or fail gracefully
    proceed = False
else:
    proceed = result.content == "yes"
```

### Availability and Constraints

AskUser **only works in a hosted runtime**, whose request loop turns it into an interaction. In local or non-hosted contexts:

- Calling AskUser returns an error result: `"AskUser requires a hosted runtime with interaction support."`
- This is intentional—AskUser requires durable interaction infrastructure that is only available in the hosted runtime.

If you encounter this error in a hosted context, it indicates a bug in the request loop's tool-call interception.

### Agent Guidance

When using AskUser, agents should:

1. Ask clear, specific questions.
2. Provide meaningful options when appropriate (rather than always using free-form).
3. Check the `timed_out` flag in the result metadata.
4. Handle timeouts gracefully (e.g., use a sensible default, retry, or fail with a clear message).
5. Use the `interaction_id` in logs or error messages for debugging.

## Web Search

`web_search.py` defines a `WebSearchProvider` contract. A provider resolves to a single `MCPServerConfig`; the runtime feeds that through the same remote-tools path as any MCP server, so the agent ends up with plain `web_search` and `web_fetch` tools.

To enable web search you must explicitly specify a provider by returning one from `build_web_search()` on their spec; it returns `None` by default, so web search is off. There's no default, so you always know who is handling your search data. Mash ships one `WebSearchProvider`, `ParallelSearchProvider`, which offers `web_search` and `web_fetch` and requires an API key.

To add another backend (Exa, Tavily, Brave), subclass `WebSearchProvider` and return its endpoint. Nothing else in the spec surface changes.

## Role In The System
- `core` and `runtime` rely on this package for the model-visible tool surface.
- Tool schemas should stay stable and predictable for prompts, execution, and tests.
