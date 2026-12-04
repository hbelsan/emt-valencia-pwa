"""SQLite persistence for saved favorite routes (Origin -> Destination)."""

import sqlite3
from typing import List, Optional

from backend.config import DATA_DIR

DB_PATH = DATA_DIR / "app.db"


def get_conn() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS saved_routes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                origin_name TEXT NOT NULL,
                origin_lat REAL NOT NULL,
                origin_lon REAL NOT NULL,
                dest_name TEXT NOT NULL,
                dest_lat REAL NOT NULL,
                dest_lon REAL NOT NULL,
                default_time TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def list_saved_routes() -> List[dict]:
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT id, name, origin_name, origin_lat, origin_lon,
                   dest_name, dest_lat, dest_lon, default_time, created_at
            FROM saved_routes
            ORDER BY id DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_saved_route(
    name: str,
    origin_name: str,
    origin_lat: float,
    origin_lon: float,
    dest_name: str,
    dest_lat: float,
    dest_lon: float,
    default_time: Optional[str] = None,
) -> dict:
    conn = get_conn()
    try:
        cur = conn.execute(
            """
            INSERT INTO saved_routes
                (name, origin_name, origin_lat, origin_lon, dest_name, dest_lat, dest_lon, default_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name.strip(),
                origin_name.strip(),
                origin_lat,
                origin_lon,
                dest_name.strip(),
                dest_lat,
                dest_lon,
                default_time.strip() if default_time else None,
            ),
        )
        conn.commit()
        return {
            "id": cur.lastrowid,
            "name": name.strip(),
            "origin_name": origin_name.strip(),
            "origin_lat": origin_lat,
            "origin_lon": origin_lon,
            "dest_name": dest_name.strip(),
            "dest_lat": dest_lat,
            "dest_lon": dest_lon,
            "default_time": default_time.strip() if default_time else None,
        }
    finally:
        conn.close()


def delete_saved_route(route_id: int) -> bool:
    conn = get_conn()
    try:
        cur = conn.execute("DELETE FROM saved_routes WHERE id = ?", (route_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()
