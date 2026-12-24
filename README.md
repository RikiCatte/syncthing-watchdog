# syncthing-watchdog

Alerts you when a Syncthing device has been silent for too long, and shows the status of your Syncthing setup in a web dashboard.

This container only observes and reports. It never changes your Syncthing configuration, never touches your files, and cannot fix a device that stopped syncing. Its only output is a notification and a read-only dashboard.

## How it works

The watchdog polls Syncthing's REST API every `CHECK_INTERVAL`. For each monitored device it records the last time the device was seen. When a device has been silent for longer than its threshold, it sends one alert, then repeats the alert every `RE_ALERT_HOURS` while the device stays silent. When the device comes back, it sends a recovery message.

At startup, before serving, the process verifies the Syncthing API and every configured notification channel (Discord webhook GET, Telegram `getMe`/`getChat`, an ntfy `poll=1` GET, SMTP login; Slack and generic webhooks are only checked for URL format and DNS/TCP reachability — nothing is posted) and exits with a non-zero status if something is not ready. With `restart: unless-stopped`, the container keeps retrying until dependencies come up. After startup there are no more checks: if Syncthing goes down later, the watchdog stays up and reports it.

## Requirements

- A running Syncthing with the GUI/API enabled and an API key (Settings → Actions → API Key).
- Docker, or Python 3.11+ to run without Docker.

## Quick start

```sh
cp .env.example .env
# edit .env: SYNCTHING_API_KEY, WEB_AUTH, and at least one notification channel
docker compose -f docker-compose.example.yml up -d --build
```

Open `http://localhost:8099` (with the default port mapping, see [Exposure and authentication](#exposure-and-authentication)).

To use the published image instead of building, set `image:` and run `docker compose pull`, then `up -d` without `--build`.

## Configuration

Variables are read from the environment. The compose file maps them from `.env`.

| Variable | Default | Description |
|---|---|---|
| `SYNCTHING_API_KEY` | (required) | Syncthing API key. |
| `SYNCTHING_URL` | `http://127.0.0.1:8384` | Syncthing base URL. The compose file sets `http://host.docker.internal:8384`. |
| `MAX_SILENCE` | `3d` | Default silence threshold. Duration with `d`, `h`, `m` units, combinable, e.g. `3d`, `12h`, `45m`, `2d6h30m`. A bare number means days. |
| `DEVICE_MAX_SILENCE` | (empty) | JSON object mapping device name or ID to a duration, e.g. `{"iPhone-16Pro": "1d12h30m"}`. Overrides the dashboard value. |
| `WATCH_DEVICES` | (empty = all) | Comma-separated device names or IDs to monitor. |
| `CHECK_INTERVAL` | `1m` | Poll interval: `<n>s`, `<n>m`, `<n>h`, `<n>d`, or plain seconds. Minimum 10 seconds. |
| `RE_ALERT_HOURS` | `24` | Hours between repeated alerts while a device stays silent. |
| `SKIP_PAUSED` | `true` | Do not alert for devices paused in Syncthing. |
| `TZ` | `UTC` | Timezone for dashboard timestamps (IANA name). |
| `WEB_BIND` | `0.0.0.0:8099` | Address the web UI binds to inside the process. |
| `WEB_AUTH` | (empty) | HTTP basic auth as `user:password`. Required when the port is reachable beyond localhost. |
| `SECRET_KEY` | (empty) | Session signing key. If empty, a random key is generated and stored in the state DB. |
| `STATE_DB` | `/data/watchdog.db` | SQLite database path. |
| `DISCORD_WEBHOOK_URL` | (empty) | Discord channel. |
| `SLACK_WEBHOOK_URL` | (empty) | Slack channel. |
| `TELEGRAM_BOT_TOKEN` | (empty) | Telegram bot token. Requires `TELEGRAM_CHAT_ID`. |
| `TELEGRAM_CHAT_ID` | (empty) | Telegram chat ID. |
| `NTFY_URL` | (empty) | ntfy topic publish URL. |
| `NTFY_TOKEN` | (empty) | ntfy access token, if the topic requires one. |
| `SMTP_HOST` | (empty) | SMTP server host. Enables the email channel. |
| `SMTP_PORT` | `587` | SMTP port. Port 465 uses implicit TLS; other ports use STARTTLS. |
| `SMTP_USERNAME` | (empty) | SMTP login. |
| `SMTP_PASSWORD` | (empty) | SMTP password. |
| `SMTP_FROM` | (empty) | Sender address. |
| `SMTP_TO` | (empty) | Comma-separated recipient addresses. |
| `GENERIC_WEBHOOK_URL` | (empty) | URL that receives a JSON POST per event. |

## Notifications

A channel activates automatically when its variables are set. At least one channel is required; the process refuses to start without one. You can enable several channels at once.

Use the **Send test notification** button in the dashboard to check each channel's configuration.

**Discord.** Server Settings → Integrations → Webhooks → New Webhook. Copy the URL into `DISCORD_WEBHOOK_URL`.

**Slack.** Create an app with an Incoming Webhook and copy its URL into `SLACK_WEBHOOK_URL`.

**Telegram.** Create a bot with @BotFather and copy the token into `TELEGRAM_BOT_TOKEN`. Send the bot a message, then read the `chat.id` from `https://api.telegram.org/bot<TOKEN>/getUpdates` and put it into `TELEGRAM_CHAT_ID`. For a group chat, add the bot to the group first.

**ntfy.** Set `NTFY_URL` to the full topic URL, e.g. `https://ntfy.sh/your-topic`. Set `NTFY_TOKEN` only if the topic requires an access token.

**Email (Gmail).**
- `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587`.
- `SMTP_USERNAME` and `SMTP_PASSWORD`: the Gmail address and an App Password. App Passwords require 2-Step Verification to be enabled on the account.
- `SMTP_FROM` must equal the authenticated Gmail address.
- `SMTP_TO`: one or more comma-separated recipients.

**Generic webhook.** `GENERIC_WEBHOOK_URL` receives a JSON POST for each event. Use it for Home Assistant, n8n, Gotify, or any endpoint that accepts JSON.

## Web dashboard

- **Syncthing server:** version, architecture, OS, uptime, device ID, GUI address, and a **Check now** button.
- **Folders:** label, folder ID, state, and last scan.
- **Monitored devices:** status, last ping, threshold in days, hours, and minutes, enabled toggle, and delete.
- **Add device:** choose a Syncthing device and a threshold.
- **Notifications:** configured channels and the test button.
- **Recent events:** alerts, recoveries, notification failures, and Syncthing API errors.

Deleting a device removes it from monitoring only. It is never removed from Syncthing.

## Thresholds

- Thresholds are durations in days, hours, and minutes (`d`, `h`, `m`, combinable, e.g. `2d6h30m`).
- `MAX_SILENCE` is the default threshold for every device.
- The dashboard sets a threshold per device, using the same days/hours/minutes fields.
- `DEVICE_MAX_SILENCE` overrides the dashboard value for the devices it names.
- `WATCH_DEVICES` limits which devices appear and are monitored.

## Exposure and authentication

`WEB_BIND` is the address the process listens on inside the container. It must be `0.0.0.0` (or leave the default) so Docker can forward traffic to it. The `ports` mapping in compose controls what is exposed on the host.

| `ports` mapping | Reachable from | `WEB_AUTH` |
|---|---|---|
| `"127.0.0.1:8099:8099"` (default) | This host only. Use an SSH tunnel for remote access. | Optional |
| `"192.168.1.10:8099:8099"` | One LAN interface | Required |
| `"8099:8099"` | All interfaces | Required |

TLS is not handled by the watchdog. If you serve it over HTTPS, put a reverse proxy in front of it (Caddy, nginx).

## Detection model and limits

- Detection lag is at most the threshold plus `CHECK_INTERVAL`.
- The SQLite database is the only memory of the watchdog. On first run, the last-seen time falls back to Syncthing's `lastSeen` value.
- A device that has never connected while being watched is first evaluated after one threshold period.
- If the state volume is lost, monitoring restarts from Syncthing's `lastSeen` values.

## Container ownership

The image runs as a non-root user `app`. Its uid and gid are assigned by Alpine at build time. Find them with:

```sh
docker compose -f docker-compose.example.yml run --rm --no-deps --entrypoint id syncthing-watchdog app
```

With the bind mount `./watch-data:/data` used in the example compose file, the host directory must be owned by that uid and gid:

```sh
mkdir -p watch-data
sudo chown -R <uid>:<gid> watch-data
```

Alternatively, use a named volume (`watchdog-data:/data`, declared under the top-level `volumes:` key). Docker copies the ownership from the image on first use, so no `chown` is needed.

## Development

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests
```

Run locally with the variables set in your shell:

```sh
export SYNCTHING_API_KEY=... SYNCTHING_URL=http://127.0.0.1:8384 WEB_AUTH=admin:change-me DISCORD_WEBHOOK_URL=...
.venv/bin/python -m syncwatch.app
```

## Contributing

Contributions are welcome — open a pull request.

## License

MIT. Copyright (c) 2026 Riki Catte. See [LICENSE](LICENSE).
