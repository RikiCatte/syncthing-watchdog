import base64
import hmac
import logging
import os
import secrets
import sys
import threading
from datetime import timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for
from waitress import serve

from . import db
from .monitor import (
    MonitorState,
    SyncthingClient,
    load_config,
    now_utc,
    parse_iso,
    poll_once,
    run_loop,
)
from .notify import (
    check_channels,
    configured_channels,
    require_at_least_one,
    send_all,
    validate_channels,
)

logger = logging.getLogger(__name__)

CHANNEL_LABELS = {
    "discord": "Discord",
    "slack": "Slack",
    "telegram": "Telegram",
    "ntfy": "ntfy",
    "smtp": "Email",
    "webhook": "Webhook",
}
EVENT_LABELS = {
    "alert": "Silent alert sent",
    "recovery": "Back online notified",
    "online": "Back online",
    "notify_error": "Notification failed",
    "api_error": "Syncthing unreachable",
}
MAX_THRESHOLD = 3650
THRESHOLD_ERROR = (
    f"Threshold must be between 1 minute and {MAX_THRESHOLD} days (hours 0-23, minutes 0-59)."
)


def fmt_ts(iso, tz_name):
    dt = parse_iso(iso)
    if dt is None:
        return ""
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
    return dt.astimezone(tz).strftime("%d %b %Y %H:%M")


def ago(iso, now=None):
    dt = parse_iso(iso)
    if dt is None:
        return ""
    seconds = int(((now or now_utc()) - dt).total_seconds())
    if seconds < 60:
        return "just now"
    parts = []
    for suffix, size in (("d", 86400), ("h", 3600), ("m", 60)):
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f"{amount}{suffix}")
        if len(parts) == 2:
            break
    return " ".join(parts) + " ago"


def fmt_uptime(seconds):
    if seconds is None:
        return ""
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def short_id(device_id):
    return f"{device_id[:7]}\u2026"


def split_duration(days):
    minutes = int(round(days * 1440))
    return minutes // 1440, (minutes % 1440) // 60, minutes % 60


def parse_duration(days_raw, hours_raw, minutes_raw):
    try:
        days, hours, minutes = (int(v or 0) for v in (days_raw, hours_raw, minutes_raw))
    except (TypeError, ValueError):
        return None
    if days < 0 or not 0 <= hours <= 23 or not 0 <= minutes <= 59:
        return None
    total = days + hours / 24 + minutes / 1440
    if not 0 < total <= MAX_THRESHOLD:
        return None
    return total


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


def _basic_auth_ok(header, expected):
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    user, sep, password = decoded.partition(":")
    if not sep:
        return False
    user_ok = hmac.compare_digest(user.encode(), expected[0].encode())
    password_ok = hmac.compare_digest(password.encode(), expected[1].encode())
    return user_ok and password_ok


def _reachability(state):
    if state.last_attempt is None:
        return "pending"
    if state.last_success is not None and state.last_error is None:
        return "ok"
    return "down"


def create_app(cfg, conn, channels, state, client):
    app = Flask(__name__)
    app.secret_key = cfg["secret_key"] or db.get_or_create_secret(conn)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # shortcut: Secure flag off because the reverse proxy terminates TLS; set True when serving HTTPS directly.
        SESSION_COOKIE_SECURE=False,
    )
    app.jinja_env.globals.update(
        fmt_ts=fmt_ts, ago=ago, fmt_uptime=fmt_uptime, short_id=short_id, split_duration=split_duration,
    )

    def get_conn():
        # sqlite connections are bound to the thread that created them; waitress serves requests from worker threads.
        if "conn" not in g:
            g.conn = db.connect(cfg["state_db"])
        return g.conn

    @app.teardown_request
    def close_conn(_exc):
        request_conn = g.pop("conn", None)
        if request_conn is not None:
            request_conn.close()

    @app.before_request
    def require_basic_auth():
        if cfg["web_auth"] is None or request.path == "/healthz" or request.method == "OPTIONS":
            return None
        if _basic_auth_ok(request.headers.get("Authorization", ""), cfg["web_auth"]):
            return None
        return Response(
            "Authentication required",
            401,
            {"WWW-Authenticate": 'Basic realm="syncthing-watchdog", charset="UTF-8"'},
        )

    @app.before_request
    def check_csrf():
        if request.method != "POST":
            return None
        token = session.get("csrf")
        sent = request.form.get("_csrf", "")
        if not token or not hmac.compare_digest(sent.encode(), token.encode()):
            abort(400, "CSRF token missing or invalid")
        for header in ("Origin", "Referer"):
            value = request.headers.get(header)
            if value and urlsplit(value).netloc.lower() != request.host.lower():
                abort(400, "cross-origin request rejected")
        return None

    @app.context_processor
    def inject_csrf():
        return {"csrf_token": csrf_token}

    @app.get("/healthz")
    def healthz():
        return Response("ok", mimetype="text/plain")

    @app.get("/")
    def dashboard():
        summary = state.summary or {}
        my_id = summary.get("myID")
        live_devices = summary.get("devices", [])
        live = {d["device_id"]: d for d in live_devices}
        rows = db.list_devices(get_conn())
        names = {live_id: d["name"] for live_id, d in live.items()}
        names.update({r["device_id"]: r["name"] for r in rows})

        now = now_utc().isoformat()
        monitored = []
        for row in rows:
            dev = live.get(row["device_id"], {})
            monitored.append({
                **row,
                "status": dev.get("status", "unknown"),
                # a connected device has just pinged even if the summary predates the state update
                "last_seen": dev.get("last_seen") or (now if dev.get("connected") else None),
            })
        known_ids = {r["device_id"] for r in rows}
        unmonitored = [
            d for d in live_devices if d["device_id"] not in known_ids and d["device_id"] != my_id
        ]
        events = [
            {
                **e,
                "label": EVENT_LABELS.get(e["kind"], e["kind"]),
                "device": names.get(e["device_id"]) or (short_id(e["device_id"]) if e["device_id"] else ""),
            }
            for e in db.recent_events(get_conn(), 20)
        ]
        counts = {
            "configured": len(live_devices),
            "connected": sum(1 for d in live_devices if d["connected"]),
            "monitored": len(rows),
        }
        return render_template(
            "dashboard.html",
            cfg=cfg,
            state=state,
            reach=_reachability(state),
            server=summary.get("server") or {},
            folders=summary.get("folders", []),
            my_id=my_id,
            counts=counts,
            monitored=monitored,
            unmonitored=unmonitored,
            events=events,
            channel_names=[CHANNEL_LABELS.get(c["type"], c["type"]) for c in channels],
        )

    @app.post("/devices")
    def add_device():
        device_id = request.form.get("device_id", "").strip()
        threshold = parse_duration(
            request.form.get("days"), request.form.get("hours"), request.form.get("minutes"))
        summary = state.summary or {}
        known = {
            d["device_id"]: d["name"]
            for d in summary.get("devices", [])
            if d["device_id"] != summary.get("myID")
        }
        if device_id not in known:
            flash("Choose a device from the Syncthing list.", "error")
        elif threshold is None:
            flash(THRESHOLD_ERROR, "error")
        else:
            db.upsert_device(get_conn(), device_id, known[device_id], threshold, True)
            flash("Device added", "ok")
        return redirect(url_for("dashboard"))

    @app.post("/devices/<device_id>")
    def update_device(device_id):
        row = db.get_device(get_conn(), device_id)
        if row is None:
            abort(404)
        threshold = parse_duration(
            request.form.get("days"), request.form.get("hours"), request.form.get("minutes"))
        if threshold is None:
            flash(THRESHOLD_ERROR, "error")
        else:
            db.upsert_device(get_conn(), device_id, row["name"], threshold, "enabled" in request.form)
            flash("Device updated", "ok")
        return redirect(url_for("dashboard"))

    @app.post("/devices/<device_id>/delete")
    def delete_device(device_id):
        db.delete_device(get_conn(), device_id)
        flash("Device removed from monitoring (Syncthing configuration unchanged)", "ok")
        return redirect(url_for("dashboard"))

    @app.post("/poll")
    def poll():
        result = poll_once(client, get_conn(), cfg, channels)
        state.record(result)
        if result["ok"]:
            flash("Check complete", "ok")
        else:
            flash(f"Syncthing unreachable: {result['error']}", "error")
        return redirect(url_for("dashboard"))

    @app.post("/test-notify")
    def test_notify():
        results = send_all(
            channels,
            "syncthing-watchdog test notification",
            "This is a test notification from syncthing-watchdog.",
        )
        failed = [r["type"] for r in results if not r["ok"]]
        message = f"Test sent: {len(results) - len(failed)} ok, {len(failed)} failed"
        if failed:
            message += f" ({', '.join(failed)})"
        flash(message, "error" if failed else "ok")
        return redirect(url_for("dashboard"))

    return app


def _monitor_thread(client, cfg, channels, stop_event, state):
    conn = db.connect(cfg["state_db"])
    try:
        run_loop(client, conn, cfg, channels, stop_event, state)
    finally:
        conn.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = load_config(os.environ)
    channels = configured_channels(os.environ)
    require_at_least_one(channels)
    validate_channels(channels)

    try:
        check_channels(channels)
    except RuntimeError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    conn = db.connect(cfg["state_db"])
    db.init_db(conn)
    client = SyncthingClient(cfg["url"], cfg["api_key"])
    state = MonitorState()
    app = create_app(cfg, conn, channels, state, client)
    result = poll_once(client, conn, cfg, channels)
    state.record(result)
    if not result.get("ok"):
        logger.error("Syncthing not ready at startup: %s", result.get("error"))
        sys.exit(1)
    conn.close()

    stop_event = threading.Event()
    threading.Thread(
        target=_monitor_thread,
        args=(client, cfg, channels, stop_event, state),
        daemon=True,
    ).start()

    host, _, port = cfg["web_bind"].rpartition(":")
    host = host.strip("[]") or "0.0.0.0"
    logger.info("web UI listening on %s:%s", host, port)
    serve(app, host=host, port=int(port))


if __name__ == "__main__":
    main()
