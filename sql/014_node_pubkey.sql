-- blr:idempotent
-- Node identity is an Ed25519 public key. tier is community until a manager promotes it.
-- A node that already has a tunnel address is the official one; the key binds on its next hello.
-- hold_rewards records the match but pays 0 until the node is trusted.
ALTER TABLE nodes
    ADD COLUMN pubkey VARCHAR(64) NOT NULL DEFAULT '',
    ADD COLUMN tier VARCHAR(16) NOT NULL DEFAULT 'community',
    ADD COLUMN hold_rewards TINYINT(1) NOT NULL DEFAULT 0;
UPDATE nodes SET tier = 'official' WHERE wg_ip <> '';
