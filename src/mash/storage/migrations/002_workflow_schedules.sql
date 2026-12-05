-- Workflow schedules replace run ticks. A run is one pass through its steps;
-- a schedule fires a new run at each cron time.

-- Runs ------------------------------------------------------------------------

UPDATE workflow_runs SET status = 'cancelled', finished_at = COALESCE(finished_at, created_at)
    WHERE status = 'waiting';
UPDATE workflow_runs SET status = 'completed' WHERE status = 'expired';

DROP INDEX IF EXISTS idx_workflow_runs_waiting;
DROP INDEX IF EXISTS idx_workflow_runs_active_dedup;
DROP INDEX IF EXISTS idx_workflow_runs_unfinished;

ALTER TABLE workflow_runs
    DROP COLUMN schedule,
    DROP COLUMN tick,
    DROP COLUMN next_tick_at,
    DROP COLUMN exit_reason,
    ADD COLUMN schedule_id TEXT,
    ADD COLUMN carry JSONB;

CREATE UNIQUE INDEX idx_workflow_runs_active_dedup
    ON workflow_runs (workflow_id, dedup_key)
    WHERE dedup_key IS NOT NULL AND status IN ('queued', 'running');
CREATE INDEX idx_workflow_runs_unfinished
    ON workflow_runs (run_id)
    WHERE status IN ('queued', 'running');
CREATE INDEX idx_workflow_runs_schedule
    ON workflow_runs (schedule_id, created_at DESC)
    WHERE schedule_id IS NOT NULL;

-- Steps and step events --------------------------------------------------------

DELETE FROM workflow_steps WHERE tick > 0;
DROP INDEX IF EXISTS idx_workflow_steps_run_ordinal;
ALTER TABLE workflow_steps DROP CONSTRAINT workflow_steps_pkey;
ALTER TABLE workflow_steps DROP COLUMN tick;
ALTER TABLE workflow_steps ADD PRIMARY KEY (run_id, step_id);
CREATE INDEX idx_workflow_steps_run_ordinal
    ON workflow_steps (run_id, ordinal);

DELETE FROM workflow_step_events WHERE tick > 0;
ALTER TABLE workflow_step_events DROP CONSTRAINT workflow_step_events_pkey;
ALTER TABLE workflow_step_events DROP COLUMN tick;
ALTER TABLE workflow_step_events ADD PRIMARY KEY (run_id, step_id, attempt, event_type);

-- Schedules --------------------------------------------------------------------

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
