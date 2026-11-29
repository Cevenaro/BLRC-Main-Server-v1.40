-- WireGuard identity of a node: tunnel address checked against the connection's source address by the node API.
ALTER TABLE nodes
    ADD COLUMN wg_ip         VARCHAR(45) NOT NULL DEFAULT '',
    ADD COLUMN wg_public_key VARCHAR(64) NOT NULL DEFAULT '';
