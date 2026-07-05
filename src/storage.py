"""已通知物件記錄與雜項狀態（SQLite），避免重複推播。"""
from __future__ import annotations

import sqlite3
from pathlib import Path


class Seen:
    def __init__(self, db_path: str | Path):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS seen ("
            "house_id TEXT PRIMARY KEY, ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS prices ("
            "house_id TEXT PRIMARY KEY, price REAL, "
            "ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
        )
        self.conn.commit()

    def is_new(self, house_id: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM seen WHERE house_id=?", (house_id,))
        return cur.fetchone() is None

    def mark(self, house_id: str):
        self.conn.execute("INSERT OR IGNORE INTO seen(house_id) VALUES(?)", (house_id,))
        self.conn.commit()

    # ---- 價格記錄（供降價偵測：refresh 掃描比對上次看到的總價）----

    def get_price(self, house_id: str) -> float | None:
        cur = self.conn.execute(
            "SELECT price FROM prices WHERE house_id=?", (house_id,))
        row = cur.fetchone()
        return row[0] if row else None

    def set_price(self, house_id: str, price: float):
        self.conn.execute(
            "INSERT INTO prices(house_id,price) VALUES(?,?) "
            "ON CONFLICT(house_id) DO UPDATE SET price=excluded.price, "
            "ts=CURRENT_TIMESTAMP", (house_id, price))
        self.conn.commit()

    # ---- 雜項狀態（心跳日期、連續失敗次數、每日統計）----

    def get_meta(self, key: str, default: str = "") -> str:
        cur = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,))
        row = cur.fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str):
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.conn.commit()
