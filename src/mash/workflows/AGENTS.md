# AGENTS Guide for `src/mash/workflows`

## Scope
Durable, observable host-level workflows: ordered step pipelines run by the
host on top of the Mash agent runtime. Dynamic fan-out may be ordinary Python
inside a `CodeStep` when its external effects use stable identities.

## What Must Stay True
- A `WorkflowSpec` supplies `steps` (a forward pipeline); it is the only
  execution shape. Step pipelines validate themselves at build time.
- Steps are `CodeStep` (deterministic Python in the host, pydantic-typed),
  `AgentStep` (one agent-loop run; pydantic-or-JSON-schema output, optional
  passthrough input, `instruction` and `skill_name`) or `SandboxCodeStep`
  (Python in the run's own sandbox folder; JSON in on stdin, JSON out on
  stdout, JSON-schema typed). Agent and sandbox steps are data.
- Every definition, registered or composed, passes `validate_definition`
  before a run starts.
- Code that invokes agents declares the statically known dependencies through
  `CodeStep.agent_ids`. Host registration rejects unresolved declarations.
- A run executes the `WorkflowDefinition` stored on its row, never the
  registry's current spec. Agent steps are stored whole as data; Python code
  steps are stored as references (registered workflow id + step id) and are
  the only thing the engine looks up in the registry. A run whose reference no
  longer resolves fails at start.
- A run repeats its steps once per tick. No schedule means one tick; with a
  schedule the last step's `done` ends the run, otherwise it waits for
  `next_tick_at` or expires. A waiting run holds no runner slot. Schedules stay
  within `schedule.py`'s bounds. Steps, step events and agent request ids are
  keyed by tick.
- A run that ends posts `run:<run_id>:exit` (source `workflow`) to its
  `origin_session_id`, if it has one. Agent steps always run in
  `run_session_id(run_id)`, never the origin session.
- A failing step gets `max_attempts` attempts before its tick fails the run.
  Cancel stops a tick at a step boundary, never mid-step.
- State threads forward: step *n*'s output merges over `workflow_input` into step
  *n+1*'s input; the final step's output is the run result.
- The workflow layer owns its persistence — `workflow_runs`, `workflow_steps`,
  `workflow_step_events` via `WorkflowStore`. Run history and step audit come
  from the store, not agent memory turns.
- A run's durable state is its store rows: a run continues by skipping its
  `completed` steps and threading their stored outputs. Store writes are
  idempotent (deterministic keys) so at-least-once step execution converges.
- A step's `attempt` stays the same when the host died in it and goes up when
  a failed step is resumed; agent request ids include it.
- A code step that fans out over agent requests keeps a durable per-item
  ledger and skips completed items when it runs again.
- Idempotency of a step's external effects is the author's job (`StepContext`
  exposes stable `run_id`/`step_id`); the framework never invents keys.
- `Host` owns workflow registration, the shared `WorkflowStore`, and
  `WorkflowService` construction.

## Change Rules
- Keep this package focused on execution, registration, and storage. No
  transport clients here.
- Registered workflows are defined in Python at build time (pydantic models +
  callables); there is no over-the-wire workflow registration. A composed
  definition runs without being registered, only through the companion's
  `/h2a/workflow-runs`, and passes the same `validate_definition`.
- If the agent-step envelope or output contract changes, update this package,
  the masher/pilot workflow agents that consume it, the README, and the tests
  together.
- If the store schema changes, update the migration, `store.py`, `WorkflowService`
  reads, and tests together.
- If the stored definition's shape changes, update `definition.py`, the
  engine's step execution, and `tests/mash/workflows/test_definition.py`
  together.
- If registration semantics change, update `HostBuilder`/`Host` tests together.

## Minimal Validation
- `python -m compileall src/mash/workflows`
- Verify a code+agent step pipeline: output threading, result persistence, a
  failed step marking the run failed with a `step.failed` audit event
  (`tests/mash/workflows/test_forward_engine.py`).
- Verify store-backed service reads and `resume_run`
  (`tests/mash/workflows/test_service_store.py`).
- Verify ticks, schedules, expiry, retries, cancel and the due-run scheduler
  (`tests/mash/workflows/test_ticks.py`).
- Verify definition serialization, resolution and schema coercion
  (`tests/mash/workflows/test_definition.py`), and that recovery runs the
  stored definition (`tests/mash/workflows/test_runner_identity.py`).
- Verify API paths for `GET /workflow`, `GET /workflow/{id}`,
  `POST /workflow/{id}/run`,
  `GET /workflow/{id}/runs/{run_id}`, `.../resume`, `.../step-events`,
  `.../events`, and not-found/conflict errors.
