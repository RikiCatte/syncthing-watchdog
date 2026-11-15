import json
import logging
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import quote

from .db import add_event, get_all_states, list_devices, set_state, upsert_device
from .notify import alert_message, recovery_message, send_all

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 10
MIN_INTERVAL = 10
_INTERVAL_RE = re.compile(r"^(\d+)([smhd]?)$")
_INTERVAL_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
_FRACTION_RE = re.compile(r"(\.\d{6})\d+")
_DURATION_RE = re.compile(r"\s*(?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?", re.IGNORECASE)
_BARE_DAYS_RE = re.compile(r"\d+")
_TRUE = {"true", "1", "yes"}
_FALSE = {"false", "0", "no"}
SERVER_KEYS = ("uptime", "myID", "startTime", "guiAddressUsed")
VERSION_KEYS = ("version", "arch", "os")


def now_utc():
    return datetime.now(timezone.utc)


class MonitorState:
    def __init__(self):
        self.summary = None
        self.last_success = None
        self.last_attempt = None
        self.last_error = None

    def record(self, result):
        self.last_attempt = now_utc().isoformat()
        if result.get("ok"):
            self.summary = result
            self.last_success = self.last_attempt
            self.last_error = None
        else:
            self.last_error = result.get("error")


def parse_iso(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(_FRACTION_RE.sub(r"\1", s))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if dt.year <= 1:
        return None
    return dt


def _latest(*values):
    dates = [d for d in map(parse_iso, values) if d is not None]
    return max(dates) if dates else None


def _days(now, since):
    return (now - since).total_seconds() / 86400


def parse_interval(s):
    match = _INTERVAL_RE.match(s.strip().lower())
    if not match:
        raise ValueError(f"invalid CHECK_INTERVAL {s!r}; use seconds or <n>s, <n>m, <n>h, <n>d")
    return max(MIN_INTERVAL, int(match.group(1)) * _INTERVAL_UNITS[match.group(2)])


def parse_bool(s):
    value = s.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(f"invalid boolean {s!r}; use true/false, 1/0 or yes/no")


def parse_web_auth(raw):
    if not raw or not raw.strip():
        return None
    user, sep, password = raw.partition(":")
    if not sep:
        raise ValueError("WEB_AUTH must be user:pass")
    if not user or not password:
        raise ValueError("WEB_AUTH user and password must not be empty")
    return (user, password)


def parse_duration_str(raw):
    if raw is None or not raw.strip():
        return None
    s = raw.strip()
    if _BARE_DAYS_RE.fullmatch(s):
        days = float(s)
    else:
        match = _DURATION_RE.fullmatch(s)
        if not match:
            return None
        d, h, m = (int(g or 0) for g in match.groups())
        days = d + h / 24 + m / 1440
    return days if days > 0 else None


def parse_overrides(raw):
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"DEVICE_MAX_SILENCE is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError("DEVICE_MAX_SILENCE must be a JSON object mapping device name or ID to a duration like '2d6h30m'")
    overrides = {}
    for key, value in data.items():
        if _is_number(value):
            days = float(value)
        elif isinstance(value, str):
            days = parse_duration_str(value)
        else:
            days = None
        if days is None or not days > 0:
            raise ValueError(f"DEVICE_MAX_SILENCE[{key!r}] must be a positive duration like '2d6h30m', got {value!r}")
        overrides[key] = days
    return overrides


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _get(env, key, default):
    return env.get(key, "").strip() or default


def _float(env, key, default):
    value = _get(env, key, default)
    try:
        return float(value)
    except ValueError:
        raise ValueError(f"{key} must be a number, got {value!r}") from None


def load_config(env):
    api_key = _get(env, "SYNCTHING_API_KEY", "")
    if not api_key:
        raise ValueError("SYNCTHING_API_KEY is required")
    watch = [d.strip() for d in env.get("WATCH_DEVICES", "").split(",") if d.strip()]
    max_silence = _get(env, "MAX_SILENCE", "3d")
    max_silence_days = parse_duration_str(max_silence)
    if max_silence_days is None:
        raise ValueError(f"MAX_SILENCE must be a duration like '2d6h30m' (or '3d', '12h', '45m'), got {max_silence!r}")
    return {
        "url": _get(env, "SYNCTHING_URL", "http://127.0.0.1:8384"),
        "api_key": api_key,
        "max_silence_days": max_silence_days,
        "overrides": parse_overrides(env.get("DEVICE_MAX_SILENCE")),
        "watch_devices": watch or None,
        "check_interval": parse_interval(_get(env, "CHECK_INTERVAL", "1m")),
        "re_alert_hours": _float(env, "RE_ALERT_HOURS", "24"),
        "skip_paused": parse_bool(_get(env, "SKIP_PAUSED", "true")),
        "state_db": _get(env, "STATE_DB", "/data/watchdog.db"),
        "tz": _get(env, "TZ", "UTC"),
        "secret_key": _get(env, "SECRET_KEY", "") or None,
        "web_bind": _get(env, "WEB_BIND", "0.0.0.0:8099"),
        "web_auth": parse_web_auth(env.get("WEB_AUTH")),
    }


class SyncthingClient:
    def __init__(self, base_url, api_key):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def get(self, path):
        req = urllib.request.Request(self.base_url + path, headers={"X-API-Key": self.api_key})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Syncthing {path} returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise RuntimeError(f"Syncthing {path} request failed: {exc}") from exc


def threshold_for(device_id, name, device_row, overrides, default):
    if device_id in overrides:
        return float(overrides[device_id])
    if name in overrides:
        return float(overrides[name])
    if device_row is not None:
        return device_row["threshold_days"]
    return default


def device_status(now, connected, paused, last_online_at, stats_last_seen, threshold_days):
    if paused:
        return "paused"
    if connected:
        return "online"
    last_ok = _latest(last_online_at, stats_last_seen)
    if last_ok is None:
        return "never_seen"
    if _days(now, last_ok) >= threshold_days:
        return "stale"
    return "offline"


def evaluate_device(now, connected, last_online_at, stats_last_seen, threshold_days,
                    last_alert_at, re_alert_hours):
    if connected:
        return ("recovery", {}) if last_alert_at else ("none", {})

    last_ok = _latest(last_online_at, stats_last_seen)
    if last_ok is None:
        return "seed", {}

    detail = {"age_days": _days(now, last_ok), "last_seen": last_ok}
    if detail["age_days"] < threshold_days:
        return "none", detail
    if last_alert_at is None:
        return "alert", detail
    hours_since_alert = (now - parse_iso(last_alert_at)).total_seconds() / 3600
    if hours_since_alert >= re_alert_hours:
        return "alert", detail
    return "none", detail


def _apply(conn, channels, now, device_id, name, threshold, state, connected, last_ok,
           action, detail):
    now_iso = now.isoformat()
    if not connected and state.get("down_since") is None and last_ok is not None:
        set_state(conn, device_id, down_since=last_ok.isoformat())

    if action == "recovery":
        down_since = parse_iso(state.get("down_since")) or now
        subject, body = recovery_message(name, device_id, _days(now, down_since))
        send_all(channels, subject, body)
        add_event(conn, device_id, "recovery", None)
        set_state(conn, device_id, last_online_at=now_iso, down_since=None,
                  first_alert_at=None, last_alert_at=None)
    elif action == "alert":
        last_seen = detail["last_seen"].strftime("%Y-%m-%d %H:%M UTC")
        subject, body = alert_message(name, device_id, detail["age_days"], threshold, last_seen)
        results = send_all(channels, subject, body)
        if any(r["ok"] for r in results):
            set_state(conn, device_id, last_alert_at=now_iso,
                      first_alert_at=state.get("first_alert_at") or now_iso)
            add_event(conn, device_id, "alert", f"silent for {detail['age_days']:.1f} days")
        else:
            add_event(conn, device_id, "notify_error", "all channels failed")
    elif action == "seed":
        set_state(conn, device_id, last_online_at=now_iso)
    elif connected:
        if state.get("down_since") is not None:
            add_event(conn, device_id, "online", None)
        set_state(conn, device_id, last_online_at=now_iso, down_since=None)


def _server_info(status, version):
    server = {k: status.get(k) for k in SERVER_KEYS}
    server.update({k: version[k] for k in VERSION_KEYS if k in version})
    if "system" in status:
        server["system"] = status["system"]
    return server


def _folder_db_status(client, folder_id):
    try:
        return client.get(f"/rest/db/status?folder={quote(folder_id, safe='')}")
    except RuntimeError as exc:
        logger.warning("folder %s status unavailable: %s", folder_id, exc)
        return {}


def _folder_summary(client):
    folders_cfg = client.get("/rest/config/folders")
    try:
        overall = client.get("/rest/db/status")
    except RuntimeError:
        overall = None

    folders = []
    for folder in folders_cfg:
        folder_id = folder["id"]
        if isinstance(overall, dict):
            status = overall.get(folder_id) or {}
        else:
            status = _folder_db_status(client, folder_id)
        folders.append({
            "id": folder_id,
            "label": folder.get("label") or folder_id,
            "paused": bool(folder.get("paused", False)),
            "state": status.get("state", "unknown"),
            # Syncthing has no dedicated last-scan field; stateChanged is the closest timestamp.
            "last_scan": status.get("stateChanged"),
        })
    return folders


def poll_once(client, conn, cfg, channels):
    try:
        status = client.get("/rest/system/status")
        my_id = status.get("myID", "")
        devices_cfg = client.get("/rest/config/devices")
        connections = client.get("/rest/system/connections").get("connections", {})
        stats = client.get("/rest/stats/device")
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc), "myID": None, "server": None, "folders": [],
                "devices": []}

    try:
        version = client.get("/rest/system/version")
    except RuntimeError as exc:
        logger.warning("system version unavailable: %s", exc)
        version = {}

    try:
        folders = _folder_summary(client)
    except Exception as exc:
        logger.warning("folder status unavailable: %s", exc)
        folders = []

    now = now_utc()
    rows = {d["device_id"]: d for d in list_devices(conn)}
    states = get_all_states(conn)
    summary = []

    for dev in devices_cfg:
        device_id = dev["deviceID"]
        if device_id == my_id:
            continue
        name = dev.get("name") or device_id
        row = rows.get(device_id)
        connected = bool(connections.get(device_id, {}).get("connected", False))
        paused = bool(dev.get("paused", False))
        state = states.get(device_id, {})
        stats_seen = stats.get(device_id, {}).get("lastSeen")
        last_ok = _latest(state.get("last_online_at"), stats_seen)
        threshold = threshold_for(device_id, name, row, cfg["overrides"], cfg["max_silence_days"])

        summary.append({
            "device_id": device_id,
            "name": name,
            "connected": connected,
            "paused": paused,
            "status": device_status(now, connected, paused, state.get("last_online_at"),
                                    stats_seen, threshold),
            "age_days": _days(now, last_ok) if last_ok else None,
            "last_seen": last_ok.isoformat() if last_ok else None,
        })

        if row is None or not row["enabled"]:
            continue
        if paused and cfg["skip_paused"]:
            continue
        if row["name"] != name:
            upsert_device(conn, device_id, name, row["threshold_days"], row["enabled"])

        action, detail = evaluate_device(now, connected, state.get("last_online_at"), stats_seen,
                                         threshold, state.get("last_alert_at"),
                                         cfg["re_alert_hours"])
        _apply(conn, channels, now, device_id, name, threshold, state, connected, last_ok,
               action, detail)

    return {"ok": True, "error": None, "myID": my_id, "server": _server_info(status, version),
            "folders": folders, "devices": summary}


def run_loop(client, conn, cfg, channels, stop_event, state):
    while not stop_event.is_set():
        try:
            summary = poll_once(client, conn, cfg, channels)
        except Exception as exc:
            summary = {"ok": False, "error": str(exc)}
        state.record(summary)
        if not summary["ok"]:
            logger.error("poll failed: %s", summary["error"])
            add_event(conn, None, "api_error", summary["error"])
        stop_event.wait(cfg["check_interval"])
