# AGENTS Guide for `src/mash/runtime`

## What Must Stay True
- `AgentSpec` remains the runtime contract for building agents.
- `HostBuilder` builds one `Host`, the unit of deploy, from the agents and workflows the app registers; the built-in companion routes every event among the host's member agents (the built-in workflow manager among them) with one structured output call, or one decision call when its spec has a decider, or answers it, and runs no agent loop or tool.
- An agent whose spec's `build_decider()` returns a provider runs no agent loop and calls no LLM on a request: one decision call, recorded with a dedupe key, then the reply. It has no tools, sandbox or MCP servers.
- `AgentRuntime` is the per-agent execution core.
- A request whose parent kind is `workflow` runs in auto mode: its turn agent
  has no approval-gated tool, no `AskUser` and no `browser_handoff`.
- `AgentServer` is the per-agent HTTP/SSE adapter.
- `Host` owns agent registration, the member list, and lifecycle.
- `host_id` is internal: new per build, shared with agent processes through `MASH_HOST_ID`, stamped on what the host writes. Clients never send it, and no session binding, lookup or filter depends on it.
- The companion reads the members from the host its own process built, never from the request.
- Hosted request execution is event-sourced through `runtime_store`.
- `RequestEngine` and the `engine/` package remain the durability boundary; a request's durable state is its `runtime_request` row and its events.
- `memory_store` and `runtime_store` remain separate responsibilities.
- `AgentRuntime` receives stores via constructor injection — it never creates or closes them.
- `Host` owns shared store instances and their lifecycle; `AgentServer` owns its own.
- Runtime servers and clients preserve the current host/session contracts.
- A message's requests form one chain: a decision ends before its agent's request does its work, and the next decision starts after it. Every one carries `root_request_id`, the first companion request's id; ids derive from it, and board entries are stamped with it.
- A routed request's id is derived from the companion's request id (`routed_request_id`), and it runs in the companion's session.
- The companion's call records its output as an event with a dedupe key, so a recovered companion request makes no model call twice and starts no routed request twice.
- An event that names an agent (`route_to`) and a workflow run's exit event (`source` `workflow`, to the workflow manager) are routed with no board read and no model call.
- Only the workflow manager has workflow tools and calls the `/h2a` workflow routes.
- A routed request reads the board at context load and records the position read; recovery rebuilds from that position.
- A cancelled conversation request leaves one board entry, saved before the cancel is announced; a cancel never leaves the request it routed to running.
- A routed request never compacts on its own; the companion writes the board's one summary.
- Interactions (approval/info/choice/browser) wait in the request loop; the answer is the `mash.interaction.end` event, so a recovered loop finds it.
- Every event a step appends has a dedupe key, so a step that runs twice after a crash appends nothing twice.
- `post_interaction` is the only way to deliver a response to a blocked interaction.

## Change Rules
- Keep the root package small. Prefer `engine/`, `events/`, and `host/` for bounded internals.
- Keep the host, transport, request coordination, and runtime lifecycle logic in this package.
- If hosted request lifecycle, replay semantics, or `RuntimeEventType` changes, update runtime docs and tests together.
- If storage contracts or store lifecycle ownership change, update `AgentSpec` docs and the runtime README Stores section.
- Only the companion routes, and only to its host's member agents. Its routed request's reply, approvals and questions reach the user through the event; nothing is relayed through the companion.
- If runtime control APIs or session semantics change, update downstream API and CLI tests together.
- If interaction types or schemas change, update the H2A RFC (`docs/rfcs/host-to-agent-protocol.md`) and client/server together.

## Minimal Validation
- `python -m compileall src/mash/runtime`
- Verify one plain hosted request path, one tool or multi-step loop path, one companion routing path, and one session-id path.
- Verify one request-engine path and one replay-oriented event-stream path.
- Verify one interaction path: `request.interaction.create` → `post_interaction` → `request.interaction.ack`.
