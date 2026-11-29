-- Node-generated id of a match: a report replayed by the node (after a reconnect) is recognised and not paid twice.
-- NULL for matches stored before this migration or reported by an older node (NULLs do not collide).
ALTER TABLE match_results
    ADD COLUMN match_uid VARCHAR(64) NULL,
    ADD UNIQUE KEY ux_match_results_uid (node_id, match_uid);
