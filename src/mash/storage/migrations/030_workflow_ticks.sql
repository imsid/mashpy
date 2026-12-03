-- Workflow runs tick on a schedule ---------------------------------------------
--
-- A run repeats its steps once per tick until its last step says done, its
-- schedule expires, it fails or it is cancelled. Between ticks it is 'waiting'
-- with next_tick_at set; a run with no schedule exits after its first tick.
--
-- schedule      {"every": seconds, "expires_at": epoch seconds}, or NULL
-- tick          the tick the run is on, from 0
-- next_tick_at  when a waiting run's next tick is due
-- exit_reason   done | expired | failed | cancelled, once the run ends
-- max_attempts  how many attempts a step gets before its tick fails
--
-- Steps and their audit events are kept per tick.

ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS schedule JSONB;
ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS tick INTEGER NOT NULL DEFAULT 0;
ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS next_tick_at DOUBLE PRECISION;
ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS exit_reason TEXT;
ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS max_attempts INTEGER NOT NULL DEFAULT 1;

UPDATE workflow_runs SET exit_reason = CASE status
    WHEN 'completed' THEN 'done'
    WHEN 'failed' THEN 'failed'
    WHEN 'cancelled' THEN 'cancelled'
END
WHERE exit_reason IS NULL AND status IN ('completed', 'failed', 'cancelled');

CREATE INDEX IF NOT EXISTS idx_workflow_runs_waiting
    ON workflow_runs(next_tick_at)
    WHERE status = 'waiting';

DROP INDEX IF EXISTS idx_workflow_runs_unfinished;
CREATE INDEX IF NOT EXISTS idx_workflow_runs_unfinished
    ON workflow_runs(run_id)
    WHERE status IN ('queued', 'running', 'waiting');

DROP INDEX IF EXISTS idx_workflow_runs_active_dedup;
CREATE UNIQUE INDEX IF NOT EXISTS idx_workflow_runs_active_dedup
    ON workflow_runs(workflow_id, dedup_key)
    WHERE dedup_key IS NOT NULL AND status IN ('queued', 'running', 'waiting');

ALTER TABLE workflow_steps ADD COLUMN IF NOT EXISTS tick INTEGER NOT NULL DEFAULT 0;
ALTER TABLE workflow_steps DROP CONSTRAINT IF EXISTS workflow_steps_pkey;
ALTER TABLE workflow_steps ADD PRIMARY KEY (run_id, tick, step_id);
DROP INDEX IF EXISTS idx_workflow_steps_run_ordinal;
CREATE INDEX IF NOT EXISTS idx_workflow_steps_run_ordinal
    ON workflow_steps(run_id, tick, ordinal);

ALTER TABLE workflow_step_events ADD COLUMN IF NOT EXISTS tick INTEGER NOT NULL DEFAULT 0;
ALTER TABLE workflow_step_events DROP CONSTRAINT IF EXISTS workflow_step_events_pkey;
ALTER TABLE workflow_step_events ADD PRIMARY KEY (run_id, tick, step_id, attempt, event_type);
