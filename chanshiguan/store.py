"""事件日志存储（SQLite）与导出。"""

from __future__ import annotations

import csv
import os
import sqlite3
import threading
import time
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    event TEXT NOT NULL,
    gid INTEGER,
    pid INTEGER,
    process_name TEXT,
    process_path TEXT,
    basis TEXT,
    result TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_gid ON events(gid);
"""

COLUMNS = [
    "id",
    "ts",
    "time_text",
    "event",
    "gid",
    "pid",
    "process_name",
    "process_path",
    "basis",
    "result",
    "detail",
]


class EventStore:
    """单进程内多线程安全的事件存储。"""

    def __init__(self, db_path: str, retention_days: int = 30) -> None:
        self.path = db_path
        self.retention_days = retention_days
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        self.purge_old()

    # ---------------------------------------------------------------- 写入

    def log(
        self,
        event: str,
        *,
        gid: int | None = None,
        pid: int | None = None,
        name: str = "",
        path: str = "",
        basis: str = "",
        result: str = "",
        detail: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, event, gid, pid, process_name, process_path,"
                " basis, result, detail) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    time.time(),
                    event,
                    gid,
                    pid,
                    name,
                    path,
                    basis,
                    result,
                    detail,
                ),
            )
            self._conn.commit()

    # ---------------------------------------------------------------- 查询

    def recent(self, limit: int = 40, gid: int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events"
        args: list[Any] = []
        if gid is not None:
            sql += " WHERE gid = ?"
            args.append(gid)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def by_event(self, event: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE event = ? ORDER BY id DESC LIMIT ?",
                (event, limit),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()
        return int(row["n"]) if row else 0

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        ts = data.get("ts")
        if ts:
            data["time_text"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        else:
            data["time_text"] = ""
        return data

    # ---------------------------------------------------------------- 维护

    def purge_old(self) -> int:
        if self.retention_days <= 0:
            return 0
        cutoff = time.time() - self.retention_days * 86400
        with self._lock:
            cur = self._conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            self._conn.commit()
            return cur.rowcount or 0

    def export_csv(self, csv_path: str) -> str:
        os.makedirs(os.path.dirname(os.path.abspath(csv_path)), exist_ok=True)
        with self._lock:
            rows = self._conn.execute("SELECT * FROM events ORDER BY id ASC").fetchall()
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as fp:
            writer = csv.DictWriter(fp, fieldnames=COLUMNS)
            writer.writeheader()
            for row in rows:
                data = self._row_to_dict(row)
                writer.writerow({key: data.get(key, "") for key in COLUMNS})
        return csv_path

    def close(self) -> None:
        with self._lock:
            self._conn.close()