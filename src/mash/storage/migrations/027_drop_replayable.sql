-- No per-agent history ------------------------------------------------------------
--
-- A request outside a conversation starts from its system prompt and message,
-- and a routed request reads its conversation's board. No request replays a
-- session's turns any more, so the flag that kept workflow turns out of that
-- replay is no longer written or read.

ALTER TABLE memory_turns DROP COLUMN IF EXISTS replayable;
