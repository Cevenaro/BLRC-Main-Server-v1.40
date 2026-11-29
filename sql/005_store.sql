-- Store metadata per catalog item (PWAPICommon StoreItem / ZCure Store). Items without a row use defaults.
CREATE TABLE IF NOT EXISTS store_items (
    item_id         INT          NOT NULL PRIMARY KEY,
    activation_type TINYINT      NOT NULL DEFAULT 0,   -- StoreItem.ActivationTypes: 0 none .. 4 stackable
    max_owned       INT          NOT NULL DEFAULT 1,
    hidden          TINYINT(1)   NOT NULL DEFAULT 0,   -- hidden items are not for sale
    unlock_level    INT          NOT NULL DEFAULT 0,
    discount        DOUBLE       NOT NULL DEFAULT 1,   -- price multiplier
    tags            VARCHAR(255) NOT NULL DEFAULT '',
    rarity          INT          NOT NULL DEFAULT 0,
    live_at         DATETIME     NULL,
    expire_at       DATETIME     NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- One row per item, currency (0 GP, 1 ZP) and EPurchaseLength (0 one day, 1 three, 2 seven, 3 thirty,
-- 4 ninety, 5 permanent). A missing length is not sold; an item with no rows at all uses default prices.
CREATE TABLE IF NOT EXISTS store_prices (
    item_id         INT     NOT NULL,
    currency        TINYINT NOT NULL,
    purchase_length TINYINT NOT NULL,
    price           INT     NOT NULL,
    PRIMARY KEY (item_id, currency, purchase_length)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
