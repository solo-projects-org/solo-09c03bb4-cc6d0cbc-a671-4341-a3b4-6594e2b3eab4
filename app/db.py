"""SQLite 存储层:版本化日档与磅单明细。

每个 (磅房, UTC 日期) 下版号自 1 起递增;整日更正即插入新版,
旧版行保留,可继续出证与复核。发布在单事务内完成,失败回滚,
已有版本不受任何影响。
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from typing import Callable, Optional, Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS versions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    weighhouse  TEXT NOT NULL,
    day         TEXT NOT NULL,
    version     INTEGER NOT NULL,
    tree_root   TEXT NOT NULL,
    digest      TEXT NOT NULL,
    slip_count  INTEGER NOT NULL,
    net_total   INTEGER NOT NULL,
    published_at TEXT NOT NULL,
    UNIQUE (weighhouse, day, version)
);
CREATE TABLE IF NOT EXISTS slips (
    version_id INTEGER NOT NULL REFERENCES versions(id) ON DELETE CASCADE,
    ticket_no  TEXT NOT NULL,
    weighed_at TEXT NOT NULL,          -- UTC ISO-8601
    minute     INTEGER NOT NULL CHECK (minute BETWEEN 0 AND 1439),
    net_kg     INTEGER NOT NULL CHECK (net_kg >= 0),
    UNIQUE (version_id, ticket_no)     -- 每条磅单唯一单号(版本内)
);
CREATE INDEX IF NOT EXISTS idx_slips_version_minute
    ON slips(version_id, minute);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------
    # 写入:整批提交并发布新版(单事务;失败回滚,原版照常供数)
    # ------------------------------------------------------------------

    def publish(
        self,
        weighhouse: str,
        day: str,
        slips: Sequence[tuple[str, str, int, int]],
        make_commitment: Callable[[int], tuple[str, str, int]],
    ) -> dict:
        """整批发布新版。slips: (ticket_no, weighed_at_iso, minute, net_kg)。

        make_commitment(version) 在事务内、版号确定后调用,返回
        (tree_root_hex, digest, net_total),使校验摘要绑定真实版号。
        任何一步失败都整体回滚,已有版本照常供数。
        """
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                (version,) = self._conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM versions "
                    "WHERE weighhouse = ? AND day = ?",
                    (weighhouse, day),
                ).fetchone()
                tree_root_hex, digest, net_total = make_commitment(version)
                published_at = _utc_now_iso()
                cur = self._conn.execute(
                    "INSERT INTO versions "
                    "(weighhouse, day, version, tree_root, digest, "
                    " slip_count, net_total, published_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (weighhouse, day, version, tree_root_hex, digest,
                     len(slips), net_total, published_at),
                )
                version_id = cur.lastrowid
                self._conn.executemany(
                    "INSERT INTO slips "
                    "(version_id, ticket_no, weighed_at, minute, net_kg) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(version_id, t, w, m, n) for (t, w, m, n) in slips],
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return {
            "weighhouse": weighhouse,
            "day": day,
            "version": version,
            "digest": digest,
            "tree_root": tree_root_hex,
            "slip_count": len(slips),
            "net_kg_total": net_total,
            "published_at": published_at,
        }

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    @staticmethod
    def _receipt_from_row(row: sqlite3.Row) -> dict:
        return {
            "weighhouse": row["weighhouse"],
            "day": row["day"],
            "version": row["version"],
            "digest": row["digest"],
            "tree_root": row["tree_root"],
            "slip_count": row["slip_count"],
            "net_kg_total": row["net_total"],
            "published_at": row["published_at"],
        }

    def get_version(
        self, weighhouse: str, day: str, version: Optional[int] = None
    ) -> Optional[dict]:
        """取指定版回执;version=None 时取最新版。无记录返回 None。"""
        if version is None:
            row = self._conn.execute(
                "SELECT * FROM versions WHERE weighhouse = ? AND day = ? "
                "ORDER BY version DESC LIMIT 1",
                (weighhouse, day),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM versions WHERE weighhouse = ? AND day = ? "
                "AND version = ?",
                (weighhouse, day, version),
            ).fetchone()
        if row is None:
            return None
        receipt = self._receipt_from_row(row)
        receipt["_id"] = row["id"]
        return receipt

    def list_versions(self, weighhouse: str, day: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM versions WHERE weighhouse = ? AND day = ? "
            "ORDER BY version",
            (weighhouse, day),
        ).fetchall()
        return [self._receipt_from_row(r) for r in rows]

    def minute_buckets(self, version_id: int) -> list[tuple[int, int]]:
        """某版本全天 1440 个 (车次, 净重) 分钟桶。"""
        rows = self._conn.execute(
            "SELECT minute, COUNT(*) AS c, SUM(net_kg) AS s FROM slips "
            "WHERE version_id = ? GROUP BY minute",
            (version_id,),
        ).fetchall()
        buckets: list[list[int]] = [[0, 0] for _ in range(1440)]
        for r in rows:
            buckets[r["minute"]] = [r["c"], r["s"]]
        return [(c, s) for c, s in buckets]
