-- blr:idempotent
-- Persistent community node onboarding queue (48h default expiry) and auto-approve policy.
CREATE TABLE IF NOT EXISTS node_onboarding_settings (
    id TINYINT NOT NULL PRIMARY KEY,
    auto_approve TINYINT(1) NOT NULL DEFAULT 0,
    ttl_seconds INT NOT NULL DEFAULT 172800,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS node_onboarding_requests (
    code VARCHAR(16) NOT NULL PRIMARY KEY,
    pubkey VARCHAR(64) NOT NULL,
    name VARCHAR(64) NOT NULL DEFAULT '',
    region VARCHAR(32) NOT NULL DEFAULT '',
    public_host VARCHAR(128) NOT NULL DEFAULT '',
    source VARCHAR(64) NOT NULL DEFAULT '',
    version VARCHAR(32) NOT NULL DEFAULT '',
    probe TINYINT(1) NOT NULL DEFAULT 0,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    created_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    UNIQUE KEY ux_node_onboarding_pubkey (pubkey),
    KEY ix_node_onboarding_status_expires (status, expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
