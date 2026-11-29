# Masher

`src/mash/agents/masher` contains Mash's built-in eval workflows, plus
dedicated eval generation and judging agents.

The package is organized along the judgment/computation line the workflow
design draws:

- `workflows.py` — both workflow definitions, typed code-step bodies, and
  `WorkflowSpec` builders.
- `context.py` — `MasherRuntimeContext`, the dependency holder code steps close
  over (the host, eval service).
- `spec.py` — `EvalAgentSpec`, `EvalJudgeAgentSpec`, provider selection,
  metadata, and generation skill registration.
- `judge.py` — the run-experiment judging prompt and response contract.

Evals are opt-in:

```python
host = HostBuilder().agent(...).enable_evals().build()
```

`enable_evals()` registers `eval-agent` and `eval-judge-agent` through the
normal agent path and both workflows, which the companion routes to. Their runs
take an `app_id` and a `policy_id` like any workflow that uses agents.

## Workflows

### `gen-synthetic-evals` — code, agent, code

```text
profile-host (code) -> generate (agent) -> persist-eval (code)
```

`workflow_input` (`GenSyntheticEvalsInput`): `user_guidance` (optional),
`row_count` (default 20, max 100).

`profile-host` reads the host's member agents and each one's declared
`AgentMetadata`. `generate` is one eval-agent loop run with the
`gen-synthetic-evals` skill; its structured output is validated against
`GeneratedEval` (row shapes, sampling categories, rubric weights summing
to 1.0). `persist-eval` enforces the exact `row_count` and writes the eval
through the eval service under the host's id, returning `{eval_id, host_id,
dataset_id, rubric_id, row_count}`. Because the generation output is memoized, a row-count failure is
terminal for the run — start a fresh run to regenerate.

### `run-experiment` — code, code, code

```text
prepare-experiment (code) -> execute-rows (code) -> judge-rows (code)
```

The input is `{eval_id}`. Preparation atomically snapshots the host's members,
agent specs, rubric, and dataset into an experiment row ledger. Execution and
judging use ordinary async Python fan-out over unfinished rows, running the
first unfinished row alone to warm the provider cache. Row statuses and
deterministic request IDs make both phases replay-safe. Judging uses the
dedicated `eval-judge-agent`; weighted-score arithmetic stays in Python.

## Registration and provider configuration

`HostBuilder.build()` constructs both eval specs, binds the shared runtime
context, registers both as visible agents, and registers both workflows.

`build_llm()` resolves the first configured of `GEMINI_API_KEY` /
`GOOGLE_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, then an OSS endpoint
via `OSS_BASE_URL` (which also requires `EVAL_AGENT_OSS_MODEL`, optionally
`OSS_API_KEY`). Per-provider model overrides: `EVAL_AGENT_GEMINI_MODEL`,
`EVAL_AGENT_OPENAI_MODEL`, `EVAL_AGENT_ANTHROPIC_MODEL`, `EVAL_AGENT_OSS_MODEL`.
The judge accepts corresponding `EVAL_JUDGE_AGENT_*_MODEL` overrides and falls
back to the generation-agent values.

The eval workflows are host members, like the workflows the app adds, so
`GET /host` lists them. The eval agents are not: the companion never routes
a message to them.
