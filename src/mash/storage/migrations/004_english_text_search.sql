-- Agents' searches (search_cortex, search_board, search_conversations) match
-- any word of the query by its English stem (mash/storage/text_search.py), so
-- their indexes hold English stems.
DROP INDEX idx_memory_turns_user_message_tsv;
CREATE INDEX idx_memory_turns_user_message_tsv
    ON memory_turns USING gin (to_tsvector('english', COALESCE(user_message, '')));
DROP INDEX idx_memory_turns_agent_response_tsv;
CREATE INDEX idx_memory_turns_agent_response_tsv
    ON memory_turns USING gin (to_tsvector('english', COALESCE(agent_response, '')));
DROP INDEX idx_cortex_entry_tsv;
CREATE INDEX idx_cortex_entry_tsv
    ON cortex_entry USING gin (to_tsvector('english', topic || ' ' || content));
