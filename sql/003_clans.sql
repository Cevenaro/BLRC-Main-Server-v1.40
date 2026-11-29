-- SP_Clan_* / SP_ClanMembers_*.
CREATE TABLE clans (
  clan_id   BIGINT       NOT NULL AUTO_INCREMENT,
  name      VARCHAR(64)  NOT NULL,
  tag       VARCHAR(8)   NOT NULL,
  owner_id  BIGINT       NOT NULL,
  motd      VARCHAR(255) NOT NULL DEFAULT '',
  created   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (clan_id),
  UNIQUE KEY uq_clans_name (name),
  UNIQUE KEY uq_clans_tag (tag)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- rank_id: EClanRank (0 leader, 1 officer, 2 member)
CREATE TABLE clan_members (
  user_id  BIGINT   NOT NULL,
  clan_id  BIGINT   NOT NULL,
  rank_id  TINYINT  NOT NULL DEFAULT 2,
  joined   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (user_id),
  KEY ix_clan_members_clan (clan_id),
  CONSTRAINT fk_clan_members_clan FOREIGN KEY (clan_id) REFERENCES clans (clan_id) ON DELETE CASCADE,
  CONSTRAINT fk_clan_members_account FOREIGN KEY (user_id) REFERENCES accounts (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
