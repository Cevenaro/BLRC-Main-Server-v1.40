-- Tables follow the original PW backend (SP_Account_*, SP_Fund_*, SP_Inventory_Item_* in PWAPICommon v0.982).

CREATE TABLE accounts (
  user_id     BIGINT       NOT NULL AUTO_INCREMENT,
  name        VARCHAR(64)  NOT NULL,
  pass_hash   VARCHAR(255) NOT NULL,
  user_type   INT          NOT NULL DEFAULT 0,
  banned      TINYINT(1)   NOT NULL DEFAULT 0,
  steam_id    BIGINT UNSIGNED NOT NULL DEFAULT 0,
  created     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  last_login  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (user_id),
  UNIQUE KEY uq_accounts_name (name)
) ENGINE=InnoDB AUTO_INCREMENT=1000 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- UserProfile; profile_data is the client's opaque blob (settings / loadouts), written by WriteProfile.
CREATE TABLE profiles (
  user_id      BIGINT       NOT NULL,
  player_name  VARCHAR(64)  NOT NULL DEFAULT '',
  experience   INT          NOT NULL DEFAULT 0,
  is_female    TINYINT(1)   NOT NULL DEFAULT 0,
  unlocks      INT          NOT NULL DEFAULT 0,
  title        INT          NOT NULL DEFAULT 0,
  badge        BIGINT       NOT NULL DEFAULT 0,
  skills       MEDIUMBLOB   NULL,
  profile_data MEDIUMBLOB   NULL,
  last_seen    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (user_id),
  KEY ix_profiles_name (player_name),
  CONSTRAINT fk_profiles_account FOREIGN KEY (user_id) REFERENCES accounts (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE funds (
  user_id  BIGINT NOT NULL,
  gp       INT    NOT NULL DEFAULT 0,
  zp       INT    NOT NULL DEFAULT 0,
  PRIMARY KEY (user_id),
  CONSTRAINT fk_funds_account FOREIGN KEY (user_id) REFERENCES accounts (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 1.40 unlock ids (sql/items.sql). With grant_all_items every account owns all of these.
CREATE TABLE catalog_items (
  item_id   INT          NOT NULL,
  name      VARCHAR(128) NOT NULL,
  category  VARCHAR(32)  NOT NULL DEFAULT '',
  PRIMARY KEY (item_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
