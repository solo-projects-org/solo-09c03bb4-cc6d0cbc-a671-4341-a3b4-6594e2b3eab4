"""SQLite 存储层:版本化日档与磅单明细。

每个 (磅房, UTC 日期) 下版号自 1 起递增;整日更正即插入新版,
旧版行保留,可继续出证与复核。发布在单事务内完成,失败回滚,
已有版本不受任何影响。

并发模型(读写分离)
------------------
* **写**:单一写连接 + 互斥锁串行化,``BEGIN IMMEDIATE`` 事务;
  任何一步失败整体回滚,已发布版本照常供数。
* **读**:每线程独立只读连接(WAL 模式)。读者只看到**已提交**
  (已发布)的数据——发布事务未提交的新版对读查询不可见;写入
  暂停(写事务挂起)期间,读查询照常完成,不被写者阻塞。
* **出证快照**:时窗出证把"取版本行 + 取分钟桶"放进**同一个显式
  读事务**。WAL 快照隔离保证:哪怕新版在查询途中提交,一次出证的
  版号、摘要、合计与凭证都来自同一个已提交版本。

``:memory:`` 数据库无法跨连接共享,退化为单连接、读写经同一互斥锁
串行化(仅用于临时测试;生产与容器均使用文件库)。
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
        self._path = path
        self._memory = path == ":memory:"
        self._lock = threading.Lock()        # 单写者互斥(内存库时亦保护读)
        self._local = threading.local()      # 每线程读连接
        self._read_conns: list[sqlite3.Connection] = []
        self._registry_lock = threading.Lock()
        # 写连接:所有发布事务都经此连接、在 _lock 保护下串行执行
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()
        with self._registry_lock:
            conns, self._read_conns = self._read_conns, []
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------

    def _read_conn(self) -> sqlite3.Connection:
        """本线程的只读连接(WAL 读者:只见已提交数据,不被写者阻塞)。"""
        if self._memory:
            return self._conn
        conn = getattr(self._local, "conn", None)
        if conn is None:
            # isolation_level=None: 关闭自动事务,显式控制读事务边界
            conn = sqlite3.connect(self._path, check_same_thread=False,
                                   isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            with self._registry_lock:
                self._read_conns.append(conn)
            self._local.conn = conn
        return conn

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
    # 查询(只读;只见已提交/已发布数据)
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

    @staticmethod
    def _select_version_row(
        conn: sqlite3.Connection,
        weighhouse: str,
        day: str,
        version: Optional[int],
    ) -> Optional[sqlite3.Row]:
        """取指定版行;version=None 时取最新已发布版。无记录返回 None。"""
        if version is None:
            return conn.execute(
                "SELECT * FROM versions WHERE weighhouse = ? AND day = ? "
                "ORDER BY version DESC LIMIT 1",
                (weighhouse, day),
            ).fetchone()
        return conn.execute(
            "SELECT * FROM versions WHERE weighhouse = ? AND day = ? "
            "AND version = ?",
            (weighhouse, day, version),
        ).fetchone()

    @staticmethod
    def _select_buckets(
        conn: sqlite3.Connection, version_id: int
    ) -> list[tuple[int, int]]:
        """某版本全天 1440 个 (车次, 净重) 分钟桶。"""
        rows = conn.execute(
            "SELECT minute, COUNT(*) AS c, SUM(net_kg) AS s FROM slips "
            "WHERE version_id = ? GROUP BY minute",
            (version_id,),
        ).fetchall()
        buckets: list[list[int]] = [[0, 0] for _ in range(1440)]
        for r in rows:
            buckets[r["minute"]] = [r["c"], r["s"]]
        return [(c, s) for c, s in buckets]

    def get_version(
        self, weighhouse: str, day: str, version: Optional[int] = None
    ) -> Optional[dict]:
        """取指定版回执;version=None 时取最新已发布版。无记录返回 None。

        只读已提交数据:未发布(未提交/已回滚)的版本一律不可见。
        """
        if self._memory:
            with self._lock:
                row = self._select_version_row(
                    self._conn, weighhouse, day, version)
        else:
            row = self._select_version_row(
                self._read_conn(), weighhouse, day, version)
        return None if row is None else self._receipt_from_row(row)

    def list_versions(self, weighhouse: str, day: str) -> list[dict]:
        """全部已发布版回执(按版号升序);未发布版本不在其列。"""
        if self._memory:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT * FROM versions WHERE weighhouse = ? AND day = ? "
                    "ORDER BY version",
                    (weighhouse, day),
                ).fetchall()
        else:
            rows = self._read_conn().execute(
                "SELECT * FROM versions WHERE weighhouse = ? AND day = ? "
                "ORDER BY version",
                (weighhouse, day),
            ).fetchall()
        return [self._receipt_from_row(r) for r in rows]

    def window_snapshot(
        self, weighhouse: str, day: str, version: Optional[int] = None
    ) -> Optional[tuple[dict, list[tuple[int, int]]]]:
        """同一读快照内取版本回执与全天分钟桶;无已发布版返回 None。

        版本行与分钟桶在同一个显式读事务中读取(WAL 快照隔离):
        即使新版在两条查询之间提交,返回的回执与桶数据也来自同一个
        已提交版本,保证出证的版号、摘要、合计与凭证互相一致。
        """
        if self._memory:
            # 单连接退化:与写互斥即等价于快照隔离
            with self._lock:
                row = self._select_version_row(
                    self._conn, weighhouse, day, version)
                if row is None:
                    return None
                return (self._receipt_from_row(row),
                        self._select_buckets(self._conn, row["id"]))
        conn = self._read_conn()
        conn.execute("BEGIN")
        try:
            row = self._select_version_row(conn, weighhouse, day, version)
            result = None if row is None else (
                self._receipt_from_row(row),
                self._select_buckets(conn, row["id"]),
            )
        except Exception:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return result
