-- Written by the running server every 10 s so the manager can show status and who is online.
CREATE TABLE IF NOT EXISTS server_status (
    id       TINYINT      NOT NULL PRIMARY KEY,
    started  DATETIME     NOT NULL,
    updated  DATETIME     NOT NULL,
    pid      INT          NOT NULL DEFAULT 0,
    version  VARCHAR(64)  NOT NULL DEFAULT '',
    ports    VARCHAR(128) NOT NULL DEFAULT '',
    online   INT          NOT NULL DEFAULT 0
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS online_sessions (
    user_id     BIGINT       NOT NULL PRIMARY KEY,
    account     VARCHAR(64)  NOT NULL,
    player_name VARCHAR(64)  NOT NULL DEFAULT '',
    roles       VARCHAR(64)  NOT NULL DEFAULT '',
    since       DATETIME     NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
