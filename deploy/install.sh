#!/usr/bin/env bash
# Installs the main server to /opt/blr-main as a systemd service.
# Run from the copied "Main Server" folder:  sudo bash deploy/install.sh
set -euo pipefail

DEST=/opt/blr-main
SRC="$(cd "$(dirname "$0")/.." && pwd)"

id blr &>/dev/null || useradd --system --home "$DEST" --shell /usr/sbin/nologin blr
mkdir -p "$DEST"
cp -r "$SRC"/blr "$SRC"/sql "$SRC"/tools "$SRC"/main.py "$SRC"/requirements.txt "$SRC"/config.example.toml "$DEST"/
[ -f "$DEST/config.toml" ] || cp "$SRC/config.toml" "$DEST/config.toml" 2>/dev/null || cp "$DEST/config.example.toml" "$DEST/config.toml"
chmod 600 "$DEST/config.toml"

python3 -m venv "$DEST/.venv"
"$DEST/.venv/bin/pip" install -q -r "$DEST/requirements.txt"
chown -R blr:blr "$DEST"

cp "$SRC/deploy/blr-main.service" /etc/systemd/system/blr-main.service
systemctl daemon-reload
systemctl enable --now blr-main

if command -v ufw &>/dev/null; then
  ufw allow 9000:9003/tcp
  ufw allow 9000/udp
fi
echo "installed; logs: journalctl -u blr-main -f"
