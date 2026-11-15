import os
import secrets
import sqlite3
from datetime import datetime, timezone

EVENTS_KEEP = 500
STATE_COLUMNS = ("last_online_at", "down_since", "first_alert_at", "last_alert_at")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    device_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    threshold_days REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    device_id TEXT PRIMARY KEY,
    last_online_at TEXT,
    down_since TEXT,
    first_alert_at TEXT,
    last_alert_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    device_id TEXT,
    kind TEXT NOT NULL,
    detail TEXT
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat()


def connect(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def get_meta(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def get_or_create_secret(conn):
    secret = get_meta(conn, "secret_key")
    if secret is None:
        secret = secrets.token_hex(32)
        set_meta(conn, "secret_key", secret)
    return secret


def list_devices(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM devices ORDER BY name")]


def get_device(conn, device_id):
    row = conn.execute("SELECT * FROM devices WHERE device_id = ?", (device_id,)).fetchone()
    return dict(row) if row else None


def upsert_device(conn, device_id, name, threshold_days, enabled):
    conn.execute(
        "INSERT INTO devices (device_id, name, threshold_days, enabled, created_at) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(device_id) DO UPDATE SET name = excluded.name, "
        "threshold_days = excluded.threshold_days, enabled = excluded.enabled",
        (device_id, name, threshold_days, int(enabled), _now()),
    )
    conn.commit()


def delete_device(conn, device_id):
    conn.execute("DELETE FROM devices WHERE device_id = ?", (device_id,))
    conn.execute("DELETE FROM state WHERE device_id = ?", (device_id,))
    conn.commit()


def get_state(conn, device_id):
    row = conn.execute("SELECT * FROM state WHERE device_id = ?", (device_id,)).fetchone()
    return dict(row) if row else None


def get_all_states(conn):
    return {r["device_id"]: dict(r) for r in conn.execute("SELECT * FROM state")}


def set_state(conn, device_id, **fields):
    fields = {k: v for k, v in fields.items() if k in STATE_COLUMNS}
    columns = ["device_id", *fields]
    placeholders = ", ".join("?" for _ in columns)
    updates = ", ".join(f"{c} = excluded.{c}" for c in fields) or "device_id = excluded.device_id"
    conn.execute(
        f"INSERT INTO state ({', '.join(columns)}) VALUES ({placeholders}) "
        f"ON CONFLICT(device_id) DO UPDATE SET {updates}",
        (device_id, *fields.values()),
    )
    conn.commit()


def add_event(conn, device_id, kind, detail):
    conn.execute(
        "INSERT INTO events (ts, device_id, kind, detail) VALUES (?, ?, ?, ?)",
        (_now(), device_id, kind, detail),
    )
    conn.execute(
        "DELETE FROM events WHERE id NOT IN "
        "(SELECT id FROM events ORDER BY id DESC LIMIT ?)",
        (EVENTS_KEEP,),
    )
    conn.commit()


def recent_events(conn, limit=20):
    rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]
