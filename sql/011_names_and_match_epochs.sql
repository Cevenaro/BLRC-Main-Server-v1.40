-- Unique player names, enforced by the database (the handler's name check alone raced with a second rename).
-- Empty names stay allowed many times (NULL in a unique index), the comparison uses the table collation, so
-- "Same" and "same" collide.
-- A soft statement: if existing profiles already share a name the ALTER fails, the Main Server logs a warning and
-- keeps running with the old application-level check. Rename the duplicates, then run this ALTER by hand.

--@soft
ALTER TABLE profiles
    ADD COLUMN name_key VARCHAR(64) GENERATED ALWAYS AS (NULLIF(player_name, '')) STORED,
    ADD UNIQUE KEY ux_profiles_name_key (name_key);

-- Who took part in which match (node, server process instance, match epoch). Written on every admitted join, read
-- when the node reports the match, so a replayed or late report is checked against the real participants and
-- survives a Main Server restart. Old rows are pruned by the Main Server after 30 days.
CREATE TABLE IF NOT EXISTS match_participants (
    node_id    INT          NOT NULL,
    instance   VARCHAR(40)  NOT NULL,
    epoch      INT          NOT NULL,
    user_id    BIGINT       NOT NULL,
    first_seen DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (node_id, instance, epoch, user_id),
    KEY ix_match_participants_seen (first_seen),
    CONSTRAINT fk_match_participants_node FOREIGN KEY (node_id) REFERENCES nodes (node_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
