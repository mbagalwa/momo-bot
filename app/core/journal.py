"""Journal des trades — SQLite."""
import sqlite3
import time
from pathlib import Path


class Journal:
    def __init__(self, db_path: Path):
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                price REAL NOT NULL,
                qty REAL NOT NULL,
                amount_usdt REAL NOT NULL,
                fee REAL NOT NULL,
                pnl REAL,
                mode TEXT NOT NULL,
                reason TEXT
            )"""
        )
        self.db.commit()

    def record(self, symbol: str, side: str, price: float, qty: float,
               amount_usdt: float, fee: float, mode: str, reason: str,
               pnl: float | None = None) -> None:
        self.db.execute(
            "INSERT INTO trades (ts, symbol, side, price, qty, amount_usdt, fee, pnl, mode, reason)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (int(time.time()), symbol, side, price, qty, amount_usdt, fee, pnl, mode, reason),
        )
        self.db.commit()

    def recent(self, limit: int = 50) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def realized_pnl(self) -> float:
        row = self.db.execute("SELECT COALESCE(SUM(pnl), 0) AS total FROM trades").fetchone()
        return float(row["total"])

    def stats(self) -> dict:
        row = self.db.execute(
            """SELECT COUNT(*) AS n,
                      SUM(CASE WHEN side='SELL' AND pnl > 0 THEN 1 ELSE 0 END) AS wins,
                      SUM(CASE WHEN side='SELL' AND pnl <= 0 THEN 1 ELSE 0 END) AS losses,
                      COALESCE(SUM(pnl), 0) AS pnl
               FROM trades"""
        ).fetchone()
        return dict(row)

    def stats_since(self, ts: int) -> dict:
        """Stats sur les trades depuis un timestamp (ex: début de journée)."""
        row = self.db.execute(
            """SELECT COUNT(*) AS n,
                      SUM(CASE WHEN side='SELL' AND pnl > 0 THEN 1 ELSE 0 END) AS wins,
                      SUM(CASE WHEN side='SELL' AND pnl <= 0 THEN 1 ELSE 0 END) AS losses,
                      COALESCE(SUM(pnl), 0) AS pnl
               FROM trades WHERE ts >= ?""",
            (ts,),
        ).fetchone()
        return dict(row)
