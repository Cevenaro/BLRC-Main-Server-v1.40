-- Career stats as named counters (kills, deaths, matches...), read by ReadStatsForUser.
CREATE TABLE IF NOT EXISTS player_stats (
    user_id BIGINT      NOT NULL,
    stat    VARCHAR(32) NOT NULL,
    value   BIGINT      NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, stat),
    CONSTRAINT fk_stats_account FOREIGN KEY (user_id) REFERENCES accounts (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- PWFriendItem: one row per direction. state: 0 pending, 1 accepted, 2 denied.
CREATE TABLE IF NOT EXISTS friends (
    owner_id  BIGINT   NOT NULL,
    friend_id BIGINT   NOT NULL,
    unique_id CHAR(36) NOT NULL,
    state     TINYINT  NOT NULL DEFAULT 0,
    added     DATETIME NOT NULL,
    PRIMARY KEY (owner_id, friend_id),
    CONSTRAINT fk_friends_owner FOREIGN KEY (owner_id) REFERENCES accounts (user_id) ON DELETE CASCADE,
    CONSTRAINT fk_friends_friend FOREIGN KEY (friend_id) REFERENCES accounts (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- PWMailItem. Attachments are unlock ids (-1 none) granted with `duration` (EPurchaseLength) when received.
CREATE TABLE IF NOT EXISTS mail (
    mail_id      CHAR(36)     NOT NULL PRIMARY KEY,
    recipient_id BIGINT       NOT NULL,
    sender_id    BIGINT       NOT NULL DEFAULT 0,
    sender_name  VARCHAR(64)  NOT NULL DEFAULT '',
    sent         DATETIME     NOT NULL,
    is_read      TINYINT(1)   NOT NULL DEFAULT 0,
    received     TINYINT(1)   NOT NULL DEFAULT 0,
    subject      VARCHAR(255) NOT NULL DEFAULT '',
    message      TEXT         NOT NULL,
    item_a       INT          NOT NULL DEFAULT -1,
    item_b       INT          NOT NULL DEFAULT -1,
    item_c       INT          NOT NULL DEFAULT -1,
    item_d       INT          NOT NULL DEFAULT -1,
    gp           INT          NOT NULL DEFAULT 0,
    zp           INT          NOT NULL DEFAULT 0,
    duration     TINYINT      NOT NULL DEFAULT 5,
    KEY ix_mail_recipient (recipient_id),
    CONSTRAINT fk_mail_recipient FOREIGN KEY (recipient_id) REFERENCES accounts (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- PWTransaction log. type is ETransactionType: 0 purchase ZP, 1 purchase GP, 2 activate, 3 apply,
-- 4 renew ZP, 5 renew GP, 6 destroy, 7 gift (mail).
CREATE TABLE IF NOT EXISTS transactions (
    transaction_id BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    time           DATETIME     NOT NULL,
    user_id        BIGINT       NOT NULL,
    type           TINYINT      NOT NULL,
    item_id        INT          NOT NULL DEFAULT 0,
    instance_id    CHAR(36)     NOT NULL DEFAULT '',
    duration       TINYINT      NOT NULL DEFAULT 0,
    amount         INT          NOT NULL DEFAULT 0,
    recipient_id   BIGINT       NOT NULL DEFAULT 0,
    KEY ix_transactions_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Destroyed items stay as rows so a granted item doesn't come back.
ALTER TABLE inventory ADD COLUMN removed TINYINT(1) NOT NULL DEFAULT 0;
