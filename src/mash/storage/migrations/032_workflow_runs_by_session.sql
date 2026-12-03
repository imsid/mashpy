-- A session reads the runs it started -----------------------------------------
--
-- The companion's runs route and the workflow_runs tool list the runs a
-- conversation started, newest first.

CREATE INDEX IF NOT EXISTS idx_workflow_runs_origin_session
    ON workflow_runs(origin_session_id, created_at DESC)
    WHERE origin_session_id IS NOT NULL;
