-- Nodes created by approving an onboarding request. Operator-created nodes stay 0.
ALTER TABLE nodes
    ADD COLUMN community TINYINT(1) NOT NULL DEFAULT 0;
