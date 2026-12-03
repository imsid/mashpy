-- A workflow run reports to the session that started it --------------------------
--
-- workflow_runs.session_id was the session a run's agent steps shared. Agent
-- steps now always run in the run's own session, and the column names the
-- session that started the run: when the run ends, the host posts its exit
-- event there.

ALTER TABLE workflow_runs RENAME COLUMN session_id TO origin_session_id;
