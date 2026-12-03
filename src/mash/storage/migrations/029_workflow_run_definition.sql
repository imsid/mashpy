-- A workflow run stores its definition ----------------------------------------
--
-- workflow_runs.definition is the WorkflowDefinition the run executes: agent
-- steps whole, as data, and Python code steps as references to the registered
-- workflow that defines them. Every resume and recovery runs these steps, never
-- whatever the registry holds now.
--
-- Runs started before this have no definition. Their rows keep '{}', and an
-- unfinished one fails through the normal path the first time the host starts
-- it, which records why.

ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS definition JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE workflow_runs ALTER COLUMN definition DROP DEFAULT;
