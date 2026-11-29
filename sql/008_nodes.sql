-- Game server nodes (blr-node agents). The manager creates a node and its token; only the sha256 is stored.
CREATE TABLE IF NOT EXISTS nodes (
    node_id     INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,
    name        VARCHAR(64)  NOT NULL,
    region      VARCHAR(32)  NOT NULL DEFAULT '',
    public_host VARCHAR(128) NOT NULL DEFAULT '',
    token_hash  CHAR(64)     NOT NULL,
    version     VARCHAR(32)  NOT NULL DEFAULT '',
    max_servers INT          NOT NULL DEFAULT 0,
    enabled     TINYINT(1)   NOT NULL DEFAULT 1,
    created     DATETIME     NOT NULL,
    last_seen   DATETIME     NULL,
    UNIQUE KEY ux_nodes_name (name),
    UNIQUE KEY ux_nodes_token (token_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Live game servers, written by the Main Server from node heartbeats. state: starting, running, stopping.
CREATE TABLE IF NOT EXISTS game_servers (
    server_id    INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,
    node_id      INT          NOT NULL,
    port         INT          NOT NULL,
    name         VARCHAR(64)  NOT NULL DEFAULT '',
    map          VARCHAR(64)  NOT NULL DEFAULT '',
    game_mode    VARCHAR(32)  NOT NULL DEFAULT '',
    players      INT          NOT NULL DEFAULT 0,
    bots         INT          NOT NULL DEFAULT 0,
    max_players  INT          NOT NULL DEFAULT 16,
    has_password TINYINT(1)   NOT NULL DEFAULT 0,
    persistent   TINYINT(1)   NOT NULL DEFAULT 0,
    state        VARCHAR(16)  NOT NULL DEFAULT 'starting',
    started      DATETIME     NOT NULL,
    updated      DATETIME     NOT NULL,
    UNIQUE KEY ux_game_servers_port (node_id, port),
    CONSTRAINT fk_game_servers_node FOREIGN KEY (node_id) REFERENCES nodes (node_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Finished matches reported by nodes. winner is the winning team index, -1 for none / free-for-all.
CREATE TABLE IF NOT EXISTS match_results (
    match_id  BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,
    server_id INT          NOT NULL,
    node_id   INT          NOT NULL,
    server_name VARCHAR(64) NOT NULL DEFAULT '',
    map       VARCHAR(64)  NOT NULL DEFAULT '',
    game_mode VARCHAR(32)  NOT NULL DEFAULT '',
    started   DATETIME     NOT NULL,
    ended     DATETIME     NOT NULL,
    winner    INT          NOT NULL DEFAULT -1,
    KEY ix_match_results_ended (ended)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS match_players (
    match_id BIGINT      NOT NULL,
    user_id  BIGINT      NOT NULL,
    name     VARCHAR(64) NOT NULL DEFAULT '',
    team     INT         NOT NULL DEFAULT -1,
    kills    INT         NOT NULL DEFAULT 0,
    deaths   INT         NOT NULL DEFAULT 0,
    assists  INT         NOT NULL DEFAULT 0,
    score    INT         NOT NULL DEFAULT 0,
    seconds  INT         NOT NULL DEFAULT 0,
    won      TINYINT(1)  NOT NULL DEFAULT 0,
    xp       INT         NOT NULL DEFAULT 0,
    gp       INT         NOT NULL DEFAULT 0,
    PRIMARY KEY (match_id, user_id),
    KEY ix_match_players_user (user_id),
    CONSTRAINT fk_match_players_match FOREIGN KEY (match_id) REFERENCES match_results (match_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
