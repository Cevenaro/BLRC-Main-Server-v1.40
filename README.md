# BLRC Main Server v1.40

**Version:** `BLRC Main Server v1.40`

Minimal, self-contained Python backend for **Blacklight: Retribution v1.40**, implementing authentication, profiles, loadouts, store/inventory, social chat, friends, clans, mail, match XP/GP rewards, the in-game server browser, and the WebSocket link for **`BLRC Community Node`** dedicated game server nodes.

> **Scope:** This repository contains strictly the core Main Server runtime and CLI administration (`tools/admin.py`). External control panels and update-distribution servers are intentionally excluded.

---

## Services & Ports

| Role | Port | Protocol | Description |
|---|---|---|---|
| **Auth** | `9000` | TCP + UDP | Login queue, availability ping, XXTEA handshake, account authentication |
| **Item** | `9001` | TCP | Player profiles, loadouts, armory inventory, Shadow Market / Mini Mart store, career stats, mail |
| **Super** | `9002` | TCP | Master server browser (`QueryServers`), presence |
| **Social** | `9003` | TCP | Global/custom chat rooms, whispers, friends list, clan management |
| **Ping** | `8999` | UDP | Server-browser latency ping responder (`T:3:0:0`) |
| **Node API** | `9010` | TCP (WS) | WebSocket endpoint (`ws://127.0.0.1:9010/node` & `/node/join`) for `BLRC Community Node` |

---

## Quick Start (Zero-Setup JSON Storage)

Requires **Python 3.11+ (tested on Python 3.13)**.

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

cp config.example.toml config.toml
python main.py
```

On first launch with `backend = "json"` (the default in `config.example.toml`):
- Creates `data/store.json` automatically and seeds all catalog items and store prices from `sql/items.sql`, `sql/runtime_items.sql`, and `sql/store.sql`.
- With `auto_register = true`, signing in from the BLR v1.40 client with any new username automatically creates that account with Rank 50 XP and starter currency.

---

## Production Setup with MySQL 8.0+ (Optional)

1. Create an empty UTF-8 database and user in MySQL 8.0+:
   ```sql
   CREATE DATABASE BLR CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
   CREATE USER 'blr'@'127.0.0.1' IDENTIFIED BY 'your-strong-password';
   GRANT ALL PRIVILEGES ON BLR.* TO 'blr'@'127.0.0.1';
   FLUSH PRIVILEGES;
   ```
2. Update `[database]` in `config.toml`:
   ```toml
   [database]
   backend = "mysql"
   host = "127.0.0.1"
   port = 3306
   name = "BLR"
   user = "blr"
   password = ""   # or export BLR_DB_PASSWORD="your-strong-password"
   ```
3. Start `python main.py` — migrations `sql/001_schema.sql` through `sql/015_onboarding.sql` and initial catalog/store seeds apply automatically on startup.

For a Linux `systemd` deployment (`/opt/blr-main`), run:

```bash
sudo bash deploy/install.sh
```

---

## Pairing a `BLRC Community Node`

By default in `config.example.toml`:

```toml
[ports]
node = { enabled = true, port = 9010 }

[nodes]
bind_address = "127.0.0.1"       # Set to "0.0.0.0" if nodes connect from another machine
auto_approve_onboarding = false  # Manual approval by default (set true for automatic pairing)
onboarding_ttl = 172800          # Pending requests remain valid for 48 hours (2 days)
```

1. Point your `BLRC Community Node` at `ws://127.0.0.1:9010/node` (or `ws://<your-main-server-ip>:9010/node`).
2. When the node starts, it submits an Ed25519 onboarding request to `/node/join` and logs an 8-character code (e.g. `ABCD1234`), which stays valid for **48 hours (`172,800 s`)**.
3. Approve the request from either the **interactive Main Server console** or **`tools/admin.py`**:
   ```bash
   # List waiting onboarding codes
   python tools/admin.py joins

   # Approve a waiting node
   python tools/admin.py approve ABCD1234
   ```
   *(Alternatively, set `auto_approve_onboarding = true` in `config.toml` or run `python tools/admin.py auto-onboard on` to pair community nodes automatically without manual approval.)*
4. Within seconds of approval, the node completes its signed Ed25519 handshake on `/node` and its dedicated game servers appear in the in-game server browser.

---

## Connecting a BLR v1.40 Game Client

The stock v1.40 client (`Region 0` / US West) connects to TCP `9000–9003` and UDP `9000` / `8999`. Either:
- Use a client launcher / `dinput8.dll` proxy pointed at `127.0.0.1` (or your server IP), **or**
- For local testing without a proxy, map `auth.blwest1.perfectworld.com`, `store.blwest1.perfectworld.com`, `blwest1.perfectworld.com`, and `chat.blwest1.perfectworld.com` to `127.0.0.1` in your OS `hosts` file.

---

## CLI & Console Administration

While `python main.py` is running interactively, you can type commands directly into stdin:

```text
accounts | add <name> <pw> | passwd <name> <pw> | ban <name> | unban <name> | online
joins | nodes | approve <code> | reject <code> | auto-onboard <on|off> | quit
```

Full offline/service administration via `tools/admin.py`:

```bash
python tools/admin.py accounts
python tools/admin.py add alice mypassword
python tools/admin.py funds alice 500000 10000
python tools/admin.py set-xp alice 6615302
python tools/admin.py joins
python tools/admin.py approve ABCD1234
python tools/admin.py nodes
python tools/admin.py node-remove 1
```

---

## Repository Layout

```text
.
├── blr/
│   ├── handlers/        # Auth, Item/Store, Super/Browser, Social/Chat/Clan/Friends/Mail handlers
│   ├── net/             # Asyncio TCP & UDP framing listeners + session registry
│   ├── nodes/           # /node & /node/join WebSocket API, Ed25519 handshake, match reward validation
│   ├── protocol/        # PWAPICommon v1.40 framing, zlib ZX compression, XXTEA cipher
│   ├── rewards/         # v1.40 FoxScoring / GP / Rank tables (snapshot.json) & payout calculator
│   └── storage/         # Storage interface, zero-setup JSON store, and async MySQL 8 store
├── sql/                 # Idempotent MySQL schema migrations (001..015) + item/store seed SQL
├── tools/
│   └── admin.py         # Standalone CLI administration tool
├── deploy/              # Minimal Linux systemd unit & installer script
├── config.example.toml  # Annotated server configuration template (defaults to 127.0.0.1)
├── main.py              # Server entry point
├── requirements.txt     # Python dependencies
└── VERSION              # Release identifier
```
