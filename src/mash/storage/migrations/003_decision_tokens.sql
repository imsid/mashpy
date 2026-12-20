-- Decision model calls (mash.model.kind = 'decision') roll up their input
-- tokens here too, so the admin can show them apart from LLM tokens. They
-- stay counted in input_tokens as well.
ALTER TABLE runtime_request
    ADD COLUMN decision_tokens BIGINT NOT NULL DEFAULT 0;
