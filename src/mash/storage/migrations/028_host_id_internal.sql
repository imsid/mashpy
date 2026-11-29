-- host_id is internal ---------------------------------------------------------------
--
-- A deployment serves one host. host_id is now the id that host takes each time
-- it is built: the serving process stamps it on the sessions, events, requests,
-- feedback and evals it writes, so a reader can tell which boot handled them.
-- Clients never send it, a session is not bound to it, and no query filters on
-- it, so the indexes that led with it go.

DROP INDEX IF EXISTS sessions_host_policy;
DROP INDEX IF EXISTS idx_runtime_event_host_cursor;
DROP INDEX IF EXISTS idx_runtime_request_host_activity;
DROP INDEX IF EXISTS eval_host_id_idx;
