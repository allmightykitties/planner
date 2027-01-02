# planner

Self-hosted, single-owner **2027 Life & Money Mission-Control** dashboard designed for an Oracle Cloud VM behind **Cloudflare Tunnel + Cloudflare Access** on a subdomain of `fiyazkoya.com` (for example `planner.fiyazkoya.com`), with zero open host ports.

## Stack & Features
- **FastAPI + SQLite (WAL)** with optimistic concurrency, audit log, and scheduled daily online backups.
- **Single-owner auth**: Argon2id password hashing, optional TOTP 2FA, HttpOnly `SameSite=Strict` session cookies (hashed tokens in SQLite), CSRF header + Origin check, persistent login rate limiting, and optional Cloudflare Access email double-check.
- **Magic Capture (`⌘K` / `Ctrl+K`)**: `google-genai` SDK (`gemini-3.5-flash-lite`) with structured JSON output (`response_json_schema`), preview chips, one-tap Confirm, and Undo (snapshot restore or surgical inverse patch).
- **Private Telegram bot + APScheduler**: locked strictly to `TELEGRAM_ALLOWED_USER_ID` in private chats for free-text Magic Capture (`Confirm` / `Cancel` / `Undo` inline buttons), `/today`, `/goals`, `/undo`, `/backup`, morning/evening briefs, and custom reminders.
- **Private `.ics` calendar feed**: token-gated (`/cal/<token>.ics`) with **non-sensitive titles only** (amounts, notes, `private` tasks, `money` tasks, and sensitive keywords are redacted automatically).
- **Installable PWA**: dark theme, standalone display, safe-area insets, service worker caching only the app shell (never `/api/*` or `/cal/*`).

---

## 1. Generate Secrets & `.env`

```bash
cp .env.example .env
chmod 600 .env
```

Generate `SECRET_KEY`, `OWNER_PASSWORD_HASH` (Argon2id), `ICS_FEED_TOKEN`, and an optional TOTP secret (requires `argon2-cffi` and `pyotp`, or run via Docker):

```bash
# With Python virtualenv:
pip install argon2-cffi pyotp
python3 -m backend.auth

# Or with Docker after first build:
docker compose run --rm planner python -m backend.auth
```

Wrap `OWNER_PASSWORD_HASH` in **single quotes** inside `.env` so Docker Compose does not interpolate `$` signs.

Optional keys in `.env`:
- `GEMINI_API_KEY`: enables Magic Capture in both web and Telegram (model defaults to `gemini-3.5-flash-lite`).
- `TELEGRAM_BOT_TOKEN` + `TELEGRAM_ALLOWED_USER_ID`: **both** are required to start the bot. Create the bot with `@BotFather` and get your numeric Telegram user ID with `@userinfobot`.
- `ICS_FEED_TOKEN`: minimum 24 random characters; leave blank to disable `/cal/*.ics` (`404`).
- `TRUST_CLOUDFLARE_ACCESS=true` + `CF_ACCESS_ALLOWED_EMAIL=you@example.com`: extra check confirming the Cloudflare Access header matches your email.

---

## 2. Run Locally (Loopback Only)

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up --build
```

Open `http://127.0.0.1:8000` (port is bound to `127.0.0.1`, never `0.0.0.0`, with `COOKIE_SECURE=false` and `cloudflared` disabled).

---

## 3. Production Deployment (Oracle Cloud VM + Zero Open Host Ports)

1. Prepare persistent data directory matching container UID `1000`:
   ```bash
   mkdir -p data/backups
   sudo chown -R 1000:1000 data
   ```
2. Create a **Cloudflare Tunnel** in Zero Trust → Networks → Tunnels:
   - Copy the tunnel token into `CLOUDFLARE_TUNNEL_TOKEN` in `.env`.
   - Add a Public Hostname route: `planner.fiyazkoya.com` → `http://planner:8000`.
3. Create a **Cloudflare Access** application protecting `planner.fiyazkoya.com` (allow only your email).
   - If you also subscribe from **Apple Calendar** to `/cal/<ICS_FEED_TOKEN>.ics`, add a **Bypass** policy specifically for path `/cal/*` (otherwise Apple Calendar cannot complete interactive Access login). The `.ics` endpoint remains protected by your unguessable `ICS_FEED_TOKEN` and exposes only non-sensitive titles.
4. Keep **port 8000 closed** in both OCI Security List / NSG and host firewall (`ufw`/`firewalld`). Only outbound tunnel traffic is needed.
5. Start:
   ```bash
   docker compose up -d --build
   docker compose ps
   ```

---

## 4. Apple Calendar & PWA Setup

- **Apple Calendar (iPhone / iPad / Mac)**: Sign in → **Settings** → copy the `.ics` subscription URL.
  - iOS/iPadOS: Settings → Calendar → Accounts → Add Account → Other → Add Subscribed Calendar.
  - macOS: Calendar → File → New Calendar Subscription…
- **Install PWA**:
  - iOS/iPadOS Safari: Share → **Add to Home Screen**.
  - macOS Safari: File → **Add to Dock**.

## 5. Backups & Restore

- Automated online SQLite backups run daily at `03:30` in `TIMEZONE` into `data/backups/planner-YYYYMMDD-HHMMSS.db` (keeps `BACKUP_KEEP`, default `14`).
- Trigger manually via **Settings → Backup SQLite** or Telegram `/backup`.
- Export raw JSON via **Settings → Export JSON**.
- To restore: stop `planner`, copy a backup over `data/planner.db` (removing stale `planner.db-wal` / `planner.db-shm`), and restart `docker compose up -d`.

## 6. Customizing Icons

Dark orbital PNG icons (`apple-touch-icon-180.png`, `icon-192.png`, `icon-512.png`, `icon-512-maskable.png`) and `icon.svg` are already generated under `frontend/icons/`. Replace them with matching filenames to customize.
