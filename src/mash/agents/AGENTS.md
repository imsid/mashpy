# AGENTS Guide for `src/mash/agents`

## What Must Stay True
- This package contains built-in agent specs, not core runtime primitives.
- Built-in agents should compose existing Mash runtime, tool, and memory APIs rather than reimplement them.
- Public exports from `src/mash/agents/__init__.py` stay stable for `HostBuilder`.
- The companion has no tools. The default makes at most one model call per
  decision, and one decision for a message one agent handles (a decision call when the spec has a decider, with no LLM call); an app's `decide` may make more, and the runtime records only its
  decision. An event that names an agent and a run's exit event are routed
  with none, whatever the companion.
- The companion's list of agents comes from each agent's `build_metadata()`
  only; the workflow manager is always on it.
- A run's exit event always goes to the workflow manager, never through the
  companion's call, so a run's result can't reach an app agent as a user
  request.
- The workflow manager never waits for a run: it starts the run and returns,
  and the run's exit event comes back as a message. A composed workflow is
  checked with `validate_definition` before it starts and never contains host
  code. Only the workflow manager has workflow tools.

## Change Rules
- Keep module-specific behavior and prompt text inside each built-in agent package.
- Avoid coupling built-in agents to `pilot` prompt structure or routing policy.
- If a built-in agent depends on logs, sessions, or host contracts, preserve those interfaces in the owning modules.

## Minimal Validation
- `python -m compileall src/mash/agents`
- Verify one import path for the exported built-in agent spec.
