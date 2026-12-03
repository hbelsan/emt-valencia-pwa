"""SQLite persistence for users, favorite places, and favorite routes.

Stored in `data/app.db`. Designed to work cleanly alongside localStorage
mirroring in the PWA so user favorites survive ephemeral container restarts
on free cloud tiers.
"""

import sqlite3
from pathlib import Path
from typing import Dict, List, Optional

from backend.config import DATA_DIR

DB_PATH = DATA_DIR / "app.db"


def get_conn() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS favorite_places (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                label TEXT NOT NULL,
                address TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS favorite_routes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                origin_name TEXT NOT NULL,
                origin_lat REAL NOT NULL,
                origin_lon REAL NOT NULL,
                dest_name TEXT NOT NULL,
                dest_lat REAL NOT NULL,
                dest_lon REAL NOT NULL,
                default_time TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def get_user_by_username(username: str) -> Optional[dict]:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT id, username, display_name, password_hash, created_at FROM users WHERE username = ?",
            (username.strip(),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_user_by_id(user_id: int) -> Optional[dict]:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT id, username, display_name, created_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def create_user(username: str, display_name: str, password_hash: str) -> dict:
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO users (username, display_name, password_hash) VALUES (?, ?, ?)",
            (username.strip().lower(), display_name.strip(), password_hash),
        )
        conn.commit()
        return {
            "id": cur.lastrowid,
            "username": username.strip().lower(),
            "display_name": display_name.strip(),
        }
    finally:
        conn.close()


def list_favorite_places(user_id: int) -> List[dict]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, label, address, lat, lon, created_at FROM favorite_places WHERE user_id = ? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_favorite_place(user_id: int, label: str, address: str, lat: float, lon: float) -> dict:
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO favorite_places (user_id, label, address, lat, lon) VALUES (?, ?, ?, ?, ?)",
            (user_id, label.strip(), address.strip(), lat, lon),
        )
        conn.commit()
        return {
            "id": cur.lastrowid,
            "label": label.strip(),
            "address": address.strip(),
            "lat": lat,
            "lon": lon,
        }
    finally:
        conn.close()


def delete_favorite_place(user_id: int, place_id: int) -> bool:
    conn = get_conn()
    try:
        cur = conn.execute(
            "DELETE FROM favorite_places WHERE id = ? AND user_id = ?",
            (place_id, user_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_favorite_routes(user_id: int) -> List[dict]:
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT id, name, origin_name, origin_lat, origin_lon,
                   dest_name, dest_lat, dest_lon, default_time, created_at
            FROM favorite_routes
            WHERE user_id = ?
            ORDER BY id DESC
            """,
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_favorite_route(
    user_id: int,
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
            INSERT INTO favorite_routes
                (user_id, name, origin_name, origin_lat, origin_lon, dest_name, dest_lat, dest_lon, default_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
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


def delete_favorite_route(user_id: int, route_id: int) -> bool:
    conn = get_conn()
    try:
        cur = conn.execute(
            "DELETE FROM favorite_routes WHERE id = ? AND user_id = ?",
            (route_id, user_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()
