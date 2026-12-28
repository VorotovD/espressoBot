import os
import sqlite3
from datetime import datetime, timezone

DB_PATH = os.getenv(
    "DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db"),
)

PROFILE_FIELDS = ("roast", "preinfusion_on", "water", "pause", "dose", "basket", "grind")
SHOT_FIELDS = (
    "roast", "preinfusion_on", "water", "pause", "dose", "basket",
    "yield", "ratio", "flow", "time", "grind", "taste", "advice",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    user_id INTEGER PRIMARY KEY,
    roast TEXT,
    preinfusion_on INTEGER,
    water REAL,
    pause REAL,
    dose REAL,
    basket REAL,
    grind TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS shots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    roast TEXT,
    preinfusion_on INTEGER,
    water REAL,
    pause REAL,
    dose REAL,
    basket REAL,
    "yield" REAL,
    ratio REAL,
    flow REAL,
    time REAL,
    grind TEXT,
    taste TEXT,
    advice TEXT
);
CREATE INDEX IF NOT EXISTS idx_shots_user ON shots(user_id, id);
"""


def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db():
    with _connect() as conn:
        conn.executescript(_SCHEMA)


def _row_to_dict(row, fields) -> dict:
    data = {f: row[f] for f in fields}
    if data.get("preinfusion_on") is not None:
        data["preinfusion_on"] = bool(data["preinfusion_on"])
    return data


# ---------- Профиль пользователя ----------

def get_profile(user_id: int):
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM profiles WHERE user_id = ?", (user_id,)
        ).fetchone()
    return _row_to_dict(row, PROFILE_FIELDS) if row else None


def update_profile(user_id: int, data: dict):
    """Обновляет только переданные не-None поля, остальные сохраняет."""
    current = get_profile(user_id) or {}
    for f in PROFILE_FIELDS:
        if f in data and data[f] is not None:
            current[f] = data[f]
    _write_profile(user_id, current)


def _write_profile(user_id: int, data: dict):
    row = {f: data.get(f) for f in PROFILE_FIELDS}
    pre = row["preinfusion_on"]
    row["preinfusion_on"] = None if pre is None else int(bool(pre))
    with _connect() as conn:
        conn.execute(
            """INSERT INTO profiles
                   (user_id, roast, preinfusion_on, water, pause, dose, basket, grind, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   roast = excluded.roast,
                   preinfusion_on = excluded.preinfusion_on,
                   water = excluded.water,
                   pause = excluded.pause,
                   dose = excluded.dose,
                   basket = excluded.basket,
                   grind = excluded.grind,
                   updated_at = excluded.updated_at""",
            (
                user_id, row["roast"], row["preinfusion_on"], row["water"],
                row["pause"], row["dose"], row["basket"], row["grind"], _now(),
            ),
        )


def clear_profile(user_id: int):
    with _connect() as conn:
        conn.execute("DELETE FROM profiles WHERE user_id = ?", (user_id,))


# ---------- История замеров ----------

def add_shot(user_id: int, data: dict, advice: str = "") -> int:
    row = {f: data.get(f) for f in SHOT_FIELDS}
    row["advice"] = advice
    if row["preinfusion_on"] is not None:
        row["preinfusion_on"] = int(bool(row["preinfusion_on"]))
    cols = ", ".join(f'"{f}"' for f in SHOT_FIELDS)
    placeholders = ", ".join("?" for _ in SHOT_FIELDS)
    with _connect() as conn:
        cur = conn.execute(
            f"INSERT INTO shots (user_id, created_at, {cols}) VALUES (?, ?, {placeholders})",
            (user_id, _now(), *[row[f] for f in SHOT_FIELDS]),
        )
        return int(cur.lastrowid)


def _shot_from_row(row) -> dict:
    shot = _row_to_dict(row, SHOT_FIELDS)
    shot["id"] = row["id"]
    shot["created_at"] = row["created_at"]
    return shot


def get_last_shot(user_id: int):
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM shots WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    return _shot_from_row(row) if row else None


def get_shots(user_id: int, limit: int = 10):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM shots WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [_shot_from_row(r) for r in rows]
