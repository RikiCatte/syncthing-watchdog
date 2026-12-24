import json
import logging
import socket
import smtplib
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 5
SMTP_TIMEOUT = 10
# Some webhook hosts (Discord via Cloudflare) reject the default
# "Python-urllib/x.y" UA with HTTP 403 / error 1010.
USER_AGENT = "syncthing-watchdog/0.1"

REQUIRED_KEYS = {
    "discord": ("webhook_url",),
    "slack": ("webhook_url",),
    "telegram": ("token", "chat_id"),
    "ntfy": ("url",),
    "smtp": ("host", "port", "username", "password", "from_addr", "to_addrs"),
    "webhook": ("url",),
}

NO_CHANNEL_MESSAGE = (
    "no notification channel configured; set at least one of DISCORD_WEBHOOK_URL, "
    "SMTP_HOST, TELEGRAM_BOT_TOKEN, NTFY_URL, SLACK_WEBHOOK_URL, GENERIC_WEBHOOK_URL"
)


def configured_channels(env):
    def get(key):
        return env.get(key, "").strip()

    channels = []
    if get("DISCORD_WEBHOOK_URL"):
        channels.append({"type": "discord", "webhook_url": get("DISCORD_WEBHOOK_URL")})
    if get("SLACK_WEBHOOK_URL"):
        channels.append({"type": "slack", "webhook_url": get("SLACK_WEBHOOK_URL")})
    if get("TELEGRAM_BOT_TOKEN") and get("TELEGRAM_CHAT_ID"):
        channels.append(
            {
                "type": "telegram",
                "token": get("TELEGRAM_BOT_TOKEN"),
                "chat_id": get("TELEGRAM_CHAT_ID"),
            }
        )
    if get("NTFY_URL"):
        channels.append({"type": "ntfy", "url": get("NTFY_URL"), "token": get("NTFY_TOKEN")})
    if get("SMTP_HOST"):
        channels.append(
            {
                "type": "smtp",
                "host": get("SMTP_HOST"),
                "port": int(get("SMTP_PORT") or 587),
                "username": get("SMTP_USERNAME"),
                "password": get("SMTP_PASSWORD"),
                "from_addr": get("SMTP_FROM"),
                "to_addrs": [a.strip() for a in get("SMTP_TO").split(",") if a.strip()],
            }
        )
    if get("GENERIC_WEBHOOK_URL"):
        channels.append({"type": "webhook", "url": get("GENERIC_WEBHOOK_URL")})
    return channels


def require_at_least_one(channels):
    if not channels:
        raise ValueError(NO_CHANNEL_MESSAGE)


def validate_channels(channels):
    for channel in channels:
        kind = channel.get("type")
        if kind not in REQUIRED_KEYS:
            raise ValueError(f"unknown notification channel type: {kind!r}")
        missing = [k for k in REQUIRED_KEYS[kind] if k not in channel]
        if missing:
            raise ValueError(f"{kind} channel missing keys: {', '.join(missing)}")


def _post_json(url, payload, headers=None, timeout=HTTP_TIMEOUT):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", USER_AGENT)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if not 200 <= resp.status < 300:
            raise RuntimeError(f"HTTP {resp.status}")


def _send_smtp(channel, subject, body):
    msg = EmailMessage()
    msg["From"] = channel["from_addr"]
    msg["To"] = ", ".join(channel["to_addrs"])
    msg["Subject"] = subject
    msg.set_content(body)

    port = channel["port"]
    if port == 465:
        server = smtplib.SMTP_SSL(channel["host"], port, timeout=SMTP_TIMEOUT)
    else:
        server = smtplib.SMTP(channel["host"], port, timeout=SMTP_TIMEOUT)
    with server:
        if port != 465:
            server.starttls()
        server.login(channel["username"], channel["password"])
        server.send_message(msg)


def send_channel(channel, subject, body):
    kind = channel["type"]
    text = f"{subject}\n\n{body}"

    if kind == "discord":
        _post_json(channel["webhook_url"], {"content": text})
    elif kind == "slack":
        _post_json(channel["webhook_url"], {"text": text})
    elif kind == "telegram":
        url = f"https://api.telegram.org/bot{channel['token']}/sendMessage"
        _post_json(url, {"chat_id": channel["chat_id"], "text": text})
    elif kind == "ntfy":
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": subject.encode("ascii", "replace").decode("ascii"),
            "Priority": "high",
        }
        if channel.get("token"):
            headers["Authorization"] = f"Bearer {channel['token']}"
        req = urllib.request.Request(channel["url"], data=body.encode("utf-8"), method="POST")
        req.add_header("User-Agent", USER_AGENT)
        for name, value in headers.items():
            req.add_header(name, value)
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            if not 200 <= resp.status < 300:
                raise RuntimeError(f"HTTP {resp.status}")
    elif kind == "smtp":
        _send_smtp(channel, subject, body)
    elif kind == "webhook":
        _post_json(channel["url"], {"title": subject, "message": body})
    else:
        raise ValueError(f"unknown notification channel type: {kind!r}")


def _http_get(url, headers=None):
    req = urllib.request.Request(url, method="GET")
    req.add_header("User-Agent", USER_AGENT)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            if not 200 <= resp.status < 300:
                raise RuntimeError(f"HTTP {resp.status}")
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        # HTTPError subclasses URLError/OSError: keep its HTTP status message.
        reason = getattr(exc, "reason", None) or exc
        raise RuntimeError(f"request failed: {reason}") from exc


def _json_error(body):
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None, "invalid JSON response"
    return data, None


def _check_discord(channel):
    data, error = _json_error(_http_get(channel["webhook_url"]))
    if error:
        return error
    if not (isinstance(data, dict) and data.get("id")):
        return "unexpected webhook response"
    return None


def _check_telegram(channel):
    base = f"https://api.telegram.org/bot{channel['token']}"
    chat = urllib.parse.urlencode({"chat_id": channel["chat_id"]})
    for path in ("/getMe", f"/getChat?{chat}"):
        data, error = _json_error(_http_get(base + path))
        if error:
            return error
        if not (isinstance(data, dict) and data.get("ok")):
            return "unexpected Bot API response"
    return None


def _check_ntfy(channel):
    parts = urllib.parse.urlsplit(channel["url"])
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    # poll=1 makes the GET terminate immediately instead of streaming.
    if not any(key == "poll" for key, _ in query):
        query.append(("poll", "1"))
    url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
    headers = {"Authorization": f"Bearer {channel['token']}"} if channel.get("token") else None
    _http_get(url, headers)
    return None


def _check_smtp(channel):
    port = channel["port"]
    try:
        constructor = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
        with constructor(channel["host"], port, timeout=SMTP_TIMEOUT) as server:
            if port != 465:
                server.starttls()
            server.login(channel["username"], channel["password"])
    except (OSError, smtplib.SMTPException) as exc:
        return str(exc) or exc.__class__.__name__
    return None


def _check_webhook_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "URL must be http(s) with a hostname"
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return "invalid URL port"
    try:
        with socket.create_connection((parts.hostname, port), timeout=HTTP_TIMEOUT):
            pass
    except OSError as exc:
        return f"connect failed: {getattr(exc, 'strerror', None) or exc}"
    return None


def _check_slack(channel):
    return _check_webhook_url(channel["webhook_url"])


def _check_webhook(channel):
    return _check_webhook_url(channel["url"])


CHANNEL_CHECKS = {
    "discord": _check_discord,
    "slack": _check_slack,
    "telegram": _check_telegram,
    "ntfy": _check_ntfy,
    "smtp": _check_smtp,
    "webhook": _check_webhook,
}


def check_channels(channels):
    failures = []
    for channel in channels:
        kind = channel["type"]
        check = CHANNEL_CHECKS.get(kind)
        if check is None:
            failures.append(f"{kind}: unknown channel type")
            continue
        try:
            reason = check(channel)
        except RuntimeError as exc:
            reason = str(exc)
        if reason:
            failures.append(f"{kind}: {reason}")
        else:
            logger.info("notification channel %s verified", kind)
    if failures:
        raise RuntimeError("notification channel(s) not ready: " + "; ".join(failures))


def send_all(channels, subject, body):
    results = []
    for channel in channels:
        kind = channel["type"]
        try:
            send_channel(channel, subject, body)
        except Exception as exc:
            logger.warning("notification via %s failed: %s", kind, exc)
            results.append({"type": kind, "ok": False, "error": str(exc)})
        else:
            logger.info("notification via %s sent", kind)
            results.append({"type": kind, "ok": True, "error": None})
    return results


def fmt_duration(days):
    minutes = round(days * 1440)
    if minutes <= 0:
        return "0m"
    d, rest = divmod(minutes, 1440)
    h, m = divmod(rest, 60)
    parts = [f"{value}{unit}" for value, unit in ((d, "d"), (h, "h"), (m, "m")) if value]
    return " ".join(parts)


def alert_message(name, device_id, days, threshold_days, last_seen_local):
    subject = f"[Syncthing] Device silent: {name}"
    body = (
        f"No connection for {fmt_duration(days)} (threshold: {fmt_duration(threshold_days)}).\n"
        f"Last seen: {last_seen_local}\n"
        f"Device ID: {device_id}"
    )
    return subject, body


def recovery_message(name, device_id, down_days):
    subject = f"[Syncthing] Device back online: {name}"
    body = f"{name} reconnected after {fmt_duration(down_days)}.\nDevice ID: {device_id}"
    return subject, body
