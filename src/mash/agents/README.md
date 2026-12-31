# Agents

`src/mash/agents` contains built-in agent specs that ship with Mash.

## What This Package Does
- Houses built-in specialists implemented on top of the normal Mash runtime APIs.
- Exposes those specs from `__init__.py` so host builders can register them directly.
- Keeps built-in agent prompts, tools, and module-specific behavior separate from generic runtime code.

## Current Built-In Agents
- `masher`: bundled workflow module containing `EvalAgentSpec` and two Masher
  eval workflows, registered by `HostBuilder.enable_evals()`. See
  [`masher/README.md`](masher/README.md).

- `companion`: the router `CompanionSpec`, registered on every host as
  `companion`; an app replaces it with a subclass through
  `HostBuilder.companion()`. Every event posted to a host starts on it. It
  runs no agent loop and has no tools. An event that names an agent goes to
  that agent, and a workflow run's exit event goes to the workflow manager,
  with no model call. Any other message goes to the spec's `decide`, by
  default one structured output call (`routing.py` holds the prompt and
  schema): the system prompt is `instructions()`, the output paragraph, then
  the host's visible member agents with their examples and the host's
  workflows under the workflow manager, then the app's Cortex profile when it
  has one, and the board follows as messages.
  A subclass can override `instructions()`, `decide()`,
  `compaction_prompt()`, `build_llm()`, `build_agent_config()`,
  `build_decider()`, `decision_board_messages()` and `max_agent_runs()`. A
  `decide` that returns a `Route` with `final=False` gets the agent's result
  back in `DecideContext.steps` and decides again; the default `decide` does so
  for a message that needs several agents. The output is a member
  agent id, and the companion starts that agent's request in the
  conversation's session with the message unchanged, or `companion`, and the
  companion answers from its prompt and the board and writes the answer on
  the board. With `build_decider()`, `decide` makes one decision call instead
  of the LLM call: a `Choice` over the same routes (`routing.route_question`) and
  whether the route is final (`routing.final_question`),
  and when `companion` wins the answer is a fixed reply listing the agents
  (`routing.companion_reply`). The decision call doesn't get the profile. The flow itself is
  `mash.runtime.engine.route`.
  Its `AgentConfig.compaction_token_threshold` (100k) is the board's: it
  writes a conversation's board summary with its own model once the last
  entry's `board_tokens` reaches it. `COMPANION_AGENT_<PROVIDER>_MODEL` sets
  its model.

- `workflow_manager`: `WorkflowManagerSpec`, registered on every host as a
  member agent, `workflow-manager`. It runs the normal request loop with
  `manage_workflow` (run a registered workflow once or on a cron schedule;
  list, pause, resume, edit or cancel the conversation's runs and schedules),
  `compose_workflow` (write a workflow from the host's agents, sandbox steps
  and code steps, checked with `validate_definition`, then run or schedule
  it) and `AskUser`. Its system prompt lists the host's workflows with their
  input schemas, and its agents and code steps for composing; it is built once
  per process. It reports on a run when the run's exit event reaches it. It
  uses the companion's model. Only it has workflow tools.

## Package Boundary
- Built-in agents should compose `mash.runtime`, `mash.tools`, `mash.memory`, and `mash.logging`.
- They should not reimplement generic runtime primitives inside this package.
