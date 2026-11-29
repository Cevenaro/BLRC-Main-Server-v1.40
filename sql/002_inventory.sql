-- Purchased items (SP_Inventory_Item_*). Items from the dev grant are generated, not stored.
CREATE TABLE inventory (
  instance_id   CHAR(36)   NOT NULL,
  user_id       BIGINT     NOT NULL,
  item_id       INT        NOT NULL,
  store_id      CHAR(36)   NOT NULL,
  purchase_type TINYINT    NOT NULL DEFAULT 0,
  duration      TINYINT    NOT NULL DEFAULT 5,
  purchased     DATETIME   NOT NULL DEFAULT CURRENT_TIMESTAMP,
  expires       DATETIME   NOT NULL,
  PRIMARY KEY (instance_id),
  KEY ix_inventory_user (user_id),
  CONSTRAINT fk_inventory_account FOREIGN KEY (user_id) REFERENCES accounts (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
