# AJA Remote Control PWA Setup (`aja.anixes.in`, Android-First)

Run AJA's mobile-first Progressive Web App over HTTPS via **Cloudflare Tunnel + Cloudflare Access** with zero inbound ports published besides SSH.

> **Related guides:** [VPS Runbook (Docker Compose)](VPS.md) · [Configuration](CONFIGURATION.md) · [Telegram Client](../clients/TELEGRAM.md)

---

## 1. Prerequisites

- Docker Compose host running AJA ([VPS.md](VPS.md))
- Domain `aja.anixes.in` managed in Cloudflare
- Cloudflare Zero Trust account (free tier supports Tunnel + Access)
- Python extra `aja[pwa]` or `aja[vps]` installed in the container (includes `PyJWT[cryptography]>=2.9` and `pywebpush>=2.5.0`)
- Android phone with Google Chrome

---

## 2. Environment Variables (`docker/.env`)

Copy `docker/.env.vps.example` to `docker/.env` if you have not already, then set:

```dotenv
# Required: strong secret for HttpOnly session cookie signing
AJA_API_TOKEN=<output of: python3 -c "import secrets; print(secrets.token_urlsafe(32))">

# Required for Cloudflare Tunnel sidecar (internal http://aja:8000)
AJA_BRIDGE_HOST=0.0.0.0
CLOUDFLARE_TUNNEL_TOKEN=<token from Cloudflare Zero Trust -> Networks -> Tunnels>

# Required for defense-in-depth (Cloudflare Access RS256 JWT + AJA session cookie)
AJA_CF_ACCESS_TEAM_DOMAIN=<your-team>.cloudflareaccess.com
AJA_CF_ACCESS_AUD=<Application Audience (AUD) tag from Access app>
AJA_AUTH_MODE=both

# Strict browser origin allowlist for CORS & WebSocket CSWSH protection
AJA_ALLOWED_ORIGINS=https://aja.anixes.in

# Safe reverse-proxy forwarding (adjust CIDR if your Docker bridge differs)
AJA_FORWARDED_ALLOW_IPS=127.0.0.1,172.16.0.0/12

# Optional Web Push overrides (leave unset to auto-generate & persist in /data/aja/pwa_vapid.json)
# AJA_VAPID_SUBJECT=mailto:admin@anixes.in
# AJA_VAPID_PUBLIC_KEY=
# AJA_VAPID_PRIVATE_KEY=
# AJA_PUSH_ENABLED=1
```

> **Security:** Never commit `docker/.env` or log `AJA_API_TOKEN`, `CLOUDFLARE_TUNNEL_TOKEN`, or `AJA_VAPID_PRIVATE_KEY`. When `AJA_VAPID_*` are omitted, AJA generates an EC P-256 keypair once and persists it atomically under `/data/aja/pwa_vapid.json` (`0600`). Do **not** rotate `pwa_vapid.json` unnecessarily — rotating VAPID keys invalidates every existing device push subscription.

---

## 3. Start AJA with the Cloudflare Tunnel Sidecar

In Cloudflare Zero Trust → **Networks → Tunnels**, create a tunnel and add a Public Hostname:

- **Hostname:** `aja.anixes.in`
- **Service:** `http://aja:8000`

Then start the stack with the `tunnel` profile:

```bash
docker compose --env-file docker/.env -f docker/docker-compose.vps.yml --profile tunnel up -d
```

Verify both containers are running and healthy:

```bash
docker compose --env-file docker/.env -f docker/docker-compose.vps.yml --profile tunnel ps
docker compose --env-file docker/.env -f docker/docker-compose.vps.yml exec aja aja healthcheck --quick
```

---

## 4. Cloudflare Access Configuration

Create a **Self-hosted** Access Application in Cloudflare Zero Trust for `aja.anixes.in`:

1. **Primary policy (App root `aja.anixes.in`):**
   - Action: `Allow`
   - Identity provider: **Email OTP** (recommended for Android Chrome reliability)
   - Rule: Include → Emails → your operator email
2. **Cookie & session settings:**
   - **SameSite Attribute:** `Lax` (never `Strict`, or OAuth/OTP redirects loop)
   - **Binding Cookie:** **Disabled** (prevents mobile Wi-Fi ↔ 5G redirect loops)
   - `HttpOnly`: Enabled
3. **Exact Bypass Application / Paths (mandatory for PWA install & service worker updates):**
   Create a separate Access policy or sub-applications with **Action: `Bypass`**, **Include: `Everyone`**, and **zero device posture checks** for these exact paths:
   - `/manifest.webmanifest`
   - `/sw.js`
   - `/favicon.ico`
   - `/icons/*`

   > Leaving these behind Access causes Android Chrome to silently fail manifest parsing, icon loading, and background `sw.js` updates when the session cookie expires.

---

## 5. Install on Android Chrome & Enable Web Push

1. Open `https://aja.anixes.in` in **Android Chrome**.
2. Complete Cloudflare Access Email OTP sign-in.
3. On the AJA sign-in screen, paste your `AJA_API_TOKEN` once (exchanged via `POST /api/v1/auth/session` for an `HttpOnly; Secure; SameSite=Lax` cookie — never stored in the URL).
4. Tap Chrome's menu (`⋮`) → **Add to Home screen** / **Install app** to install **AJA Console**.
5. Launch **AJA Console** from your home screen.
6. Open **Settings** (sliders icon) → **Notifications**:
   - Confirm status reads `enabled (off)` (or `unavailable` if `pywebpush>=2.5.0` is missing on the server).
   - Tap **Enable push**, grant Android notification permission, and verify status changes to `subscribed`.
7. Tap **Send test** and confirm:
   - A push notification arrives on Android with the monochrome badge icon.
   - Tapping the notification opens the app directly to `/approvals`.
   - The bell icon **Inbox** shows the test item and clears unread count when clicked.

---

## 6. Operations & Troubleshooting

- **Pushes fail with HTTP `410` / `404`:** Expected when a browser rotates or revokes an endpoint. AJA automatically prunes stale subscriptions from `/data/aja/pwa_push_subscriptions.json`.
- **Rate limit / duplicates:** `WebPushDispatcher` reuses AJA's notifier policy (max **10 notifications/min** and **5-minute dedup** per event type + message). Explicit **Send test** calls bypass dedup.
- **No push transport (`push_available: false`):** Install `aja[pwa]` (or `pywebpush>=2.5.0`) and restart AJA. The notification inbox continues recording events while push transport is unavailable.
- **WS disconnects after Access expiry:** AJA probes `/api/v1/auth-ping` on disconnect and halts retry loops on `401` or redirects — reload to refresh your Cloudflare Access cookie.

### Persisted PWA files under `AJA_DATA_DIR` (`/data/aja`)

| File | Purpose |
|------|---------|
| `pwa_vapid.json` | EC P-256 VAPID keypair (`0600` on POSIX) |
| `pwa_push_subscriptions.json` | Registered browser PushSubscriptions (`0600`, max 50, deduped by endpoint) |
| `pwa_notifications.json` | Notification inbox FIFO (last 200 items) |

---

## 7. Phase 4 Checklist (Telegram Retirement — Frozen Until Ready)

Do **not** remove Telegram files yet. Keep Telegram frozen while using the PWA daily for **1–2 weeks**. Once verified on Android Chrome:

- [ ] Approvals, Vault edits, Chat streaming, and Reminders work reliably from the PWA on Wi-Fi and 5G
- [ ] Background Web Push delivered for both a scheduled reminder and an approval request
- [ ] Cloudflare Access cookie refresh and re-login work cleanly with zero cache poisoning
- [ ] Only then open a single cleanup PR removing `tg_client.py`, `telegram_gateway.py`, `telegram_menu.py`, `telegram_local.py`, `telegram_listener.py`, `/telegram/*` routes, and `python-telegram-bot`
