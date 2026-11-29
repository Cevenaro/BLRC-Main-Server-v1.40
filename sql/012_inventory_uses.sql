-- How many units a purchase put on one inventory row (x1, x5, x10, x25, x50).
ALTER TABLE inventory ADD COLUMN uses INT NOT NULL DEFAULT 1;
