-- Schema for every Mash Postgres table: runtime event store, memory store,
-- Cortex, workflows, sessions, and evals. Later changes go in new numbered
-- files next to this one.

-- Runtime event store --------------------------------------------------------

CREATE TABLE runtime_event_log (
    event_id        BIGSERIAL,
    request_id      TEXT,
    trace_id        TEXT,
    agent_id        TEXT NOT NULL,
    session_id      TEXT,
    host_id         TEXT,
    workflow_id     TEXT,
    workflow_run_id TEXT,
    seq             INTEGER,
    event_type      TEXT NOT NULL,
    loop_index      INTEGER,
    step_key        TEXT,
    dedupe_key      TEXT,
    payload         JSONB NOT NULL,
    created_at      DOUBLE PRECISION NOT NULL
);

CREATE UNIQUE INDEX idx_runtime_event_event_id
    ON runtime_event_log (event_id);
CREATE UNIQUE INDEX idx_runtime_event_request_seq
    ON runtime_event_log (request_id, seq)
    WHERE request_id IS NOT NULL AND seq IS NOT NULL;
CREATE UNIQUE INDEX idx_runtime_event_dedupe
    ON runtime_event_log (request_id, dedupe_key)
    WHERE request_id IS NOT NULL AND dedupe_key IS NOT NULL;
CREATE INDEX idx_runtime_event_request
    ON runtime_event_log (request_id, seq)
    WHERE request_id IS NOT NULL;
CREATE INDEX idx_runtime_event_session
    ON runtime_event_log (session_id, event_id)
    WHERE session_id IS NOT NULL;
CREATE INDEX idx_runtime_event_agent_cursor
    ON runtime_event_log (agent_id, event_id);
CREATE INDEX idx_runtime_event_session_cursor
    ON runtime_event_log (agent_id, session_id, event_id);
CREATE INDEX idx_runtime_event_trace_cursor
    ON runtime_event_log (agent_id, trace_id, event_id);
CREATE INDEX idx_runtime_event_type
    ON runtime_event_log (event_type);
CREATE INDEX idx_runtime_event_unowned_created
    ON runtime_event_log (created_at)
    WHERE request_id IS NULL;
CREATE INDEX idx_runtime_thought_traces
    ON runtime_event_log (agent_id, trace_id, created_at DESC, event_id DESC)
    WHERE trace_id IS NOT NULL
      AND event_type = 'chat.end'
      AND jsonb_typeof(payload -> 'thought_summary') = 'string'
      AND (payload ->> 'thought_summary') ~ '[^[:space:]]';

CREATE TABLE runtime_request (
    request_id         TEXT PRIMARY KEY,
    status             TEXT NOT NULL,
    terminal_seq       INTEGER,
    updated_at         DOUBLE PRECISION NOT NULL,
    agent_id           TEXT,
    session_id         TEXT,
    started_by         TEXT NOT NULL DEFAULT 'user',
    started_at         DOUBLE PRECISION,
    parent_request_id  TEXT,
    recoveries         INTEGER NOT NULL DEFAULT 0,
    trace_id           TEXT,
    host_id            TEXT,
    workflow_id        TEXT,
    workflow_run_id    TEXT,
    last_event_at      DOUBLE PRECISION,
    input_tokens       BIGINT NOT NULL DEFAULT 0,
    output_tokens      BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens  BIGINT NOT NULL DEFAULT 0,
    cache_write_tokens BIGINT NOT NULL DEFAULT 0,
    app_id             TEXT,
    policy_id          TEXT,
    -- Input tokens of decision model calls (mash.model.kind = 'decision'), so
    -- the admin can show them apart. They are counted in input_tokens as well.
    decision_tokens    BIGINT NOT NULL DEFAULT 0
);

CREATE INDEX idx_runtime_request_activity
    ON runtime_request (last_event_at DESC);
CREATE INDEX idx_runtime_request_agent_activity
    ON runtime_request (agent_id, last_event_at DESC);
CREATE INDEX idx_runtime_request_finished
    ON runtime_request (updated_at)
    WHERE status <> 'running';
CREATE INDEX idx_runtime_request_parent
    ON runtime_request (parent_request_id)
    WHERE parent_request_id IS NOT NULL;
CREATE INDEX idx_runtime_request_running
    ON runtime_request (agent_id)
    WHERE status = 'running';
CREATE INDEX idx_runtime_request_session_activity
    ON runtime_request (session_id, last_event_at DESC)
    WHERE session_id IS NOT NULL;
CREATE INDEX idx_runtime_request_session_status
    ON runtime_request (session_id, status);

CREATE TABLE runtime_request_seq (
    request_id TEXT PRIMARY KEY,
    last_seq   INTEGER NOT NULL
);

CREATE TABLE runtime_feedback (
    feedback_id   BIGSERIAL PRIMARY KEY,
    feedback_type TEXT NOT NULL,
    message       TEXT NOT NULL,
    agent_id      TEXT NOT NULL,
    host_id       TEXT,
    session_id    TEXT,
    request_id    TEXT,
    trace_id      TEXT,
    context       JSONB NOT NULL,
    created_at    DOUBLE PRECISION NOT NULL
);

CREATE INDEX idx_runtime_feedback_agent_created
    ON runtime_feedback (agent_id, created_at);
CREATE INDEX idx_runtime_feedback_message_fts
    ON runtime_feedback USING gin (to_tsvector('simple', COALESCE(message, '')));

CREATE TABLE otel_export_cursor (
    name       TEXT PRIMARY KEY,
    event_id   BIGINT NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL
);

-- Policies, sessions, and events ---------------------------------------------

CREATE TABLE policies (
    policy_id  TEXT PRIMARY KEY,
    policy     JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    host_id    TEXT NOT NULL,
    policy_id  TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE events (
    session_id  TEXT NOT NULL REFERENCES sessions (session_id),
    event_id    TEXT NOT NULL,
    seq         BIGSERIAL,
    status      TEXT NOT NULL
        CHECK (status IN ('queued', 'started', 'completed', 'failed', 'cancelled')),
    request_id  TEXT,
    body        JSONB NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at  TIMESTAMPTZ,
    response    JSONB,
    error       JSONB,
    closed_at   TIMESTAMPTZ,
    PRIMARY KEY (session_id, event_id)
);

CREATE UNIQUE INDEX events_one_active
    ON events (session_id)
    WHERE status = 'started';
CREATE INDEX events_queue
    ON events (session_id, seq)
    WHERE status = 'queued';
CREATE UNIQUE INDEX events_request
    ON events (request_id)
    WHERE request_id IS NOT NULL;
CREATE INDEX events_seq
    ON events (seq);

-- Memory store ---------------------------------------------------------------

CREATE TABLE memory_turns (
    trace_id        TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    agent_id        TEXT NOT NULL,
    user_message    TEXT NOT NULL,
    agent_response  TEXT NOT NULL,
    context_tokens  BIGINT NOT NULL DEFAULT 0,
    workflow_id     TEXT,
    workflow_run_id TEXT,
    task_id         TEXT,
    metadata        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      DOUBLE PRECISION NOT NULL,
    app_id          TEXT,
    seq             BIGINT NOT NULL,
    tokens          BIGINT NOT NULL DEFAULT 0,
    board_tokens    BIGINT NOT NULL DEFAULT 0
);

CREATE INDEX idx_memory_turns_agent
    ON memory_turns (agent_id);
CREATE INDEX idx_memory_turns_session_order
    ON memory_turns (session_id, agent_id, created_at, trace_id);
CREATE UNIQUE INDEX idx_memory_turns_session_seq
    ON memory_turns (session_id, seq);
CREATE INDEX idx_memory_turns_app_agent
    ON memory_turns (app_id, agent_id)
    WHERE app_id IS NOT NULL;
CREATE INDEX idx_memory_turns_app_created
    ON memory_turns (app_id, created_at)
    WHERE app_id IS NOT NULL AND workflow_id IS NULL;
CREATE INDEX idx_memory_turns_workflow
    ON memory_turns (agent_id, workflow_id)
    WHERE workflow_id IS NOT NULL;
CREATE INDEX idx_memory_turns_workflow_run
    ON memory_turns (agent_id, workflow_run_id)
    WHERE workflow_run_id IS NOT NULL;
-- Agents' searches match any word of the query by its English stem
-- (mash/storage/text_search.py), so these indexes hold English stems.
CREATE INDEX idx_memory_turns_user_message_tsv
    ON memory_turns USING gin (to_tsvector('english', COALESCE(user_message, '')));
CREATE INDEX idx_memory_turns_agent_response_tsv
    ON memory_turns USING gin (to_tsvector('english', COALESCE(agent_response, '')));

CREATE TABLE memory_signals (
    trace_id     TEXT NOT NULL REFERENCES memory_turns (trace_id) ON DELETE CASCADE,
    session_id   TEXT NOT NULL,
    agent_id     TEXT NOT NULL,
    signal_name  TEXT NOT NULL,
    signal_value JSONB NOT NULL,
    PRIMARY KEY (trace_id, signal_name)
);

CREATE INDEX idx_memory_signals_agent_name
    ON memory_signals (agent_id, signal_name);
CREATE INDEX idx_memory_signals_agent_session
    ON memory_signals (agent_id, session_id);

CREATE TABLE memory_session (
    agent_id         TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    turn_count       BIGINT NOT NULL,
    last_activity_at DOUBLE PRECISION NOT NULL,
    context_tokens   BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (agent_id, session_id)
);

CREATE INDEX idx_memory_session_activity
    ON memory_session (agent_id, last_activity_at DESC, session_id);

CREATE TABLE memory_logs (
    id          BIGSERIAL PRIMARY KEY,
    agent_id    TEXT NOT NULL,
    session_id  TEXT,
    trace_id    TEXT,
    event_class TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    created_at  DOUBLE PRECISION NOT NULL,
    payload     JSONB NOT NULL
);

CREATE INDEX idx_memory_logs_agent_id
    ON memory_logs (agent_id);
CREATE INDEX idx_memory_logs_session_id
    ON memory_logs (session_id);
CREATE INDEX idx_memory_logs_trace_id
    ON memory_logs (trace_id);

-- Cortex ---------------------------------------------------------------------

CREATE TABLE cortex_app (
    app_id        TEXT PRIMARY KEY,
    profile       TEXT NOT NULL DEFAULT '',
    built_through DOUBLE PRECISION NOT NULL DEFAULT 0,
    version       BIGINT NOT NULL DEFAULT 0,
    updated_at    DOUBLE PRECISION NOT NULL,
    last_build    JSONB
);

CREATE TABLE cortex_entry (
    entry_id   TEXT PRIMARY KEY,
    app_id     TEXT NOT NULL REFERENCES cortex_app (app_id) ON DELETE CASCADE,
    topic      TEXT NOT NULL,
    content    TEXT NOT NULL,
    origin     TEXT NOT NULL,
    sources    JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX idx_cortex_entry_app
    ON cortex_entry (app_id, updated_at DESC);
-- English stems, as in the memory_turns search indexes.
CREATE INDEX idx_cortex_entry_tsv
    ON cortex_entry USING gin (to_tsvector('english', topic || ' ' || content));

-- Workflows ------------------------------------------------------------------

CREATE SEQUENCE workflow_run_finished_seq;

CREATE TABLE workflow_runs (
    run_id            TEXT PRIMARY KEY,
    workflow_id       TEXT NOT NULL,
    status            TEXT NOT NULL,
    workflow_input    JSONB NOT NULL DEFAULT '{}'::jsonb,
    result            JSONB,
    error             TEXT,
    dedup_key         TEXT,
    origin_session_id TEXT,
    created_at        DOUBLE PRECISION NOT NULL,
    started_at        DOUBLE PRECISION,
    finished_at       DOUBLE PRECISION,
    finished_seq      BIGINT,
    recoveries        INTEGER NOT NULL DEFAULT 0,
    app_id            TEXT,
    policy_id         TEXT,
    policy            JSONB,
    definition        JSONB NOT NULL,
    max_attempts      INTEGER NOT NULL DEFAULT 1,
    schedule_id       TEXT,
    carry             JSONB
);

CREATE UNIQUE INDEX idx_workflow_runs_active_dedup
    ON workflow_runs (workflow_id, dedup_key)
    WHERE dedup_key IS NOT NULL AND status IN ('queued', 'running');
CREATE INDEX idx_workflow_runs_finished_at
    ON workflow_runs (finished_at)
    WHERE status IN ('completed', 'failed', 'cancelled');
CREATE INDEX idx_workflow_runs_finished_seq
    ON workflow_runs (finished_seq)
    WHERE finished_seq IS NOT NULL;
CREATE INDEX idx_workflow_runs_origin_session
    ON workflow_runs (origin_session_id, created_at DESC)
    WHERE origin_session_id IS NOT NULL;
CREATE INDEX idx_workflow_runs_status
    ON workflow_runs (status);
CREATE INDEX idx_workflow_runs_unfinished
    ON workflow_runs (run_id)
    WHERE status IN ('queued', 'running');
CREATE INDEX idx_workflow_runs_schedule
    ON workflow_runs (schedule_id, created_at DESC)
    WHERE schedule_id IS NOT NULL;
CREATE INDEX idx_workflow_runs_wf_created
    ON workflow_runs (workflow_id, created_at);

CREATE TABLE workflow_steps (
    run_id           TEXT NOT NULL REFERENCES workflow_runs (run_id) ON DELETE CASCADE,
    workflow_id      TEXT NOT NULL,
    step_id          TEXT NOT NULL,
    ordinal          INTEGER NOT NULL,
    kind             TEXT NOT NULL,
    status           TEXT NOT NULL,
    input_snapshot   JSONB,
    output_snapshot  JSONB,
    error            TEXT,
    attempt          INTEGER NOT NULL DEFAULT 1,
    agent_request_id TEXT,
    started_at       DOUBLE PRECISION,
    finished_at      DOUBLE PRECISION,
    PRIMARY KEY (run_id, step_id)
);

CREATE INDEX idx_workflow_steps_run_ordinal
    ON workflow_steps (run_id, ordinal);
CREATE INDEX idx_workflow_steps_wf
    ON workflow_steps (workflow_id);

CREATE TABLE workflow_step_events (
    run_id      TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    step_id     TEXT NOT NULL,
    attempt     INTEGER NOT NULL DEFAULT 1,
    event_type  TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    at          DOUBLE PRECISION NOT NULL,
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (run_id, step_id, attempt, event_type)
);

CREATE INDEX idx_workflow_step_events_run
    ON workflow_step_events (run_id, at, seq);
CREATE INDEX idx_workflow_step_events_wf
    ON workflow_step_events (workflow_id, at);

CREATE TABLE workflow_schedules (
    schedule_id       TEXT PRIMARY KEY,
    workflow_id       TEXT NOT NULL,
    definition        JSONB NOT NULL,
    workflow_input    JSONB NOT NULL DEFAULT '{}'::jsonb,
    max_attempts      INTEGER NOT NULL DEFAULT 1,
    cron              TEXT NOT NULL,
    until             DOUBLE PRECISION,
    status            TEXT NOT NULL,
    end_reason        TEXT,
    next_fire_at      DOUBLE PRECISION,
    fires             INTEGER NOT NULL DEFAULT 0,
    failures          INTEGER NOT NULL DEFAULT 0,
    last_run_id       TEXT,
    settled_run_id    TEXT,
    last_output       JSONB,
    origin_session_id TEXT,
    app_id            TEXT,
    policy_id         TEXT,
    dedup_key         TEXT,
    created_at        DOUBLE PRECISION NOT NULL,
    ended_at          DOUBLE PRECISION
);

CREATE UNIQUE INDEX idx_workflow_schedules_open_dedup
    ON workflow_schedules (workflow_id, dedup_key)
    WHERE dedup_key IS NOT NULL AND status IN ('active', 'paused');
CREATE INDEX idx_workflow_schedules_due
    ON workflow_schedules (next_fire_at)
    WHERE status = 'active' AND next_fire_at IS NOT NULL;
CREATE INDEX idx_workflow_schedules_origin_session
    ON workflow_schedules (origin_session_id, created_at DESC)
    WHERE origin_session_id IS NOT NULL;
CREATE INDEX idx_workflow_schedules_wf_created
    ON workflow_schedules (workflow_id, created_at DESC);

-- Evals ----------------------------------------------------------------------

CREATE TABLE eval (
    eval_id        TEXT PRIMARY KEY,
    host_id        TEXT NOT NULL,
    user_guidance  TEXT NOT NULL DEFAULT '',
    dataset_id     TEXT NOT NULL,
    rubric_id      TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE eval_dataset (
    dataset_id TEXT PRIMARY KEY,
    eval_id    TEXT NOT NULL REFERENCES eval (eval_id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE eval_dataset_row (
    row_id               TEXT PRIMARY KEY,
    dataset_id           TEXT NOT NULL REFERENCES eval_dataset (dataset_id) ON DELETE CASCADE,
    input                TEXT NOT NULL,
    scenario_description TEXT NOT NULL,
    sampling_category    TEXT NOT NULL,
    expected_behavior    TEXT NOT NULL,
    target_agents        JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX eval_dataset_row_dataset_idx
    ON eval_dataset_row (dataset_id);

CREATE TABLE eval_rubric (
    rubric_id             TEXT PRIMARY KEY,
    eval_id               TEXT NOT NULL REFERENCES eval (eval_id) ON DELETE CASCADE,
    global_scoring_prompt TEXT NOT NULL,
    criteria              JSONB NOT NULL,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE eval_experiment (
    experiment_id       TEXT PRIMARY KEY,
    eval_id             TEXT NOT NULL REFERENCES eval (eval_id) ON DELETE CASCADE,
    workflow_run_id     TEXT,
    target_host_id      TEXT,
    agent_spec_snapshot JSONB NOT NULL,
    host_composition    JSONB NOT NULL DEFAULT '{}'::jsonb,
    rubric_snapshot     JSONB NOT NULL DEFAULT '{}'::jsonb,
    status              TEXT NOT NULL DEFAULT 'pending',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at        TIMESTAMPTZ
);

CREATE INDEX eval_experiment_eval_id_idx
    ON eval_experiment (eval_id);
CREATE UNIQUE INDEX eval_experiment_workflow_run_idx
    ON eval_experiment (workflow_run_id)
    WHERE workflow_run_id IS NOT NULL;

CREATE TABLE eval_experiment_run (
    run_id         TEXT PRIMARY KEY,
    experiment_id  TEXT NOT NULL REFERENCES eval_experiment (experiment_id) ON DELETE CASCADE,
    row_id         TEXT NOT NULL,
    ordinal        INTEGER NOT NULL DEFAULT 0,
    input          TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending',
    actual_output  TEXT,
    weighted_score NUMERIC(5, 4),
    scores         JSONB NOT NULL DEFAULT '{}'::jsonb,
    session_id     TEXT,
    error          TEXT,
    metrics        JSONB,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (experiment_id, row_id)
);

CREATE INDEX eval_experiment_run_experiment_idx
    ON eval_experiment_run (experiment_id);
CREATE INDEX eval_experiment_run_status_idx
    ON eval_experiment_run (experiment_id, status, ordinal);
