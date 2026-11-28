"""前缀和 Merkle 承诺:日档分时数据的校验摘要与对数级时窗凭证。

设计
----
一个 UTC 日划分为 1440 个分钟桶(每桶: 车次数、净重合计)。对每个分钟
边界 k(0..1440)定义前缀聚合::

    P[k] = (bucket[0..k-1] 的车次合计, bucket[0..k-1] 的净重合计)

共 1441 个边界值,依次放入一棵 2048 叶的 Merkle 树(叶 1441..2047 为
确定性填充叶)。发布回执的校验摘要为::

    digest = SHA256(域分隔 ‖ 磅房 ‖ 日期 ‖ 版号 ‖ 树根)

时窗 [s, e)(左闭右开、按分钟对齐)的凭证只含:

* P[s]、P[e] 两个边界值(累计车次、累计净重);
* 两个叶子的 Merkle 认证路径(各 log2(2048)=11 个哈希)。

时窗合计 = P[e] - P[s]。凭证规模相对日档分钟数(1440)至多对数增长,
与时窗宽度无关;空窗(P[e] == P[s],合计为零)同样可以出证与复核。

可靠性:树根经回执摘要与(磅房, 日期, 版号)绑定;伪造边界值或路径
需要找到 SHA-256 原像/碰撞,合计由两个被承诺的边界值相减唯一确定。
本模块只依赖标准库,服务端与稽核员离线工具共用同一份实现。
"""

from __future__ import annotations

import hashlib
import struct
from typing import Sequence

MINUTES_PER_DAY = 1440
BOUNDARY_POINTS = MINUTES_PER_DAY + 1  # 前缀边界值个数: 1441 (k = 0..1440)
TREE_LEAVES = 2048                     # 不小于 1441 的最小 2 的幂
TREE_DEPTH = 11                        # log2(2048)
HASH_LEN = 32

_LEAF_DOMAIN = b"WM1L"   # 边界值叶子
_NODE_DOMAIN = b"WM1N"   # 内部节点
_PAD_DOMAIN = b"WM1P"    # 填充叶子
_RECEIPT_DOMAIN = b"WM1R"  # 回执摘要

_HEXDIGITS = set("0123456789abcdef")


class ProofError(ValueError):
    """凭证材料格式非法。"""


# ---------------------------------------------------------------------------
# 基础哈希
# ---------------------------------------------------------------------------

def leaf_hash(k: int, trips: int, net_kg: int) -> bytes:
    """边界值叶子: H(域 ‖ k:u32 ‖ 累计车次:u64 ‖ 累计净重:u64)。"""
    return hashlib.sha256(
        _LEAF_DOMAIN + struct.pack(">IQQ", k, trips, net_kg)
    ).digest()


def pad_hash(k: int) -> bytes:
    """填充叶子(确定性,双方均可独立计算)。"""
    return hashlib.sha256(_PAD_DOMAIN + struct.pack(">I", k)).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(_NODE_DOMAIN + left + right).digest()


def receipt_digest(weighhouse: str, day: str, version: int, root: bytes) -> str:
    """发布回执校验摘要,绑定 (磅房, 日期, 版号) 与 Merkle 树根。"""
    if len(root) != HASH_LEN:
        raise ValueError("root must be 32 bytes")
    wh = weighhouse.encode("utf-8")
    d = day.encode("ascii")
    h = hashlib.sha256()
    h.update(_RECEIPT_DOMAIN)
    h.update(struct.pack(">I", len(wh)))
    h.update(wh)
    h.update(struct.pack(">I", len(d)))
    h.update(d)
    h.update(struct.pack(">Q", version))
    h.update(root)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 建树与出证(服务端)
# ---------------------------------------------------------------------------

def prefix_aggregates(
    minute_buckets: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    """由 1440 个 (车次, 净重) 分钟桶计算 1441 个前缀边界值 P[0..1440]。"""
    if len(minute_buckets) != MINUTES_PER_DAY:
        raise ValueError(f"need {MINUTES_PER_DAY} minute buckets")
    out = [(0, 0)]
    trips, net = 0, 0
    for b_trips, b_net in minute_buckets:
        trips += b_trips
        net += b_net
        out.append((trips, net))
    return out


def build_levels(prefix: Sequence[tuple[int, int]]) -> list[list[bytes]]:
    """建完整 Merkle 树,返回各层(levels[0] 为叶子层,levels[-1] 为根)。"""
    if len(prefix) != BOUNDARY_POINTS:
        raise ValueError(f"need {BOUNDARY_POINTS} boundary points")
    leaves = [leaf_hash(k, prefix[k][0], prefix[k][1])
              for k in range(BOUNDARY_POINTS)]
    leaves.extend(pad_hash(k) for k in range(BOUNDARY_POINTS, TREE_LEAVES))
    levels = [leaves]
    while len(levels[-1]) > 1:
        cur = levels[-1]
        levels.append([node_hash(cur[i], cur[i + 1])
                       for i in range(0, len(cur), 2)])
    return levels


def tree_root(levels: Sequence[Sequence[bytes]]) -> bytes:
    return levels[-1][0]


def authentication_path(levels: Sequence[Sequence[bytes]], k: int) -> list[str]:
    """叶子 k 的 Merkle 认证路径(自叶向根,共 TREE_DEPTH 个兄弟哈希)。"""
    if not 0 <= k < TREE_LEAVES:
        raise ValueError("leaf index out of range")
    path: list[str] = []
    idx = k
    for level in levels[:-1]:
        path.append(level[idx ^ 1].hex())
        idx >>= 1
    return path


def _boundary_node(prefix, levels, k: int) -> dict:
    trips, net = prefix[k]
    return {
        "k": k,
        "trips": trips,
        "net_kg": net,
        "path": authentication_path(levels, k),
    }


def build_window_proof(
    prefix: Sequence[tuple[int, int]],
    levels: Sequence[Sequence[bytes]],
    start_minute: int,
    end_minute: int,
) -> dict:
    """为时窗 [start_minute, end_minute) 出证(左闭右开)。"""
    if not 0 <= start_minute <= end_minute <= MINUTES_PER_DAY:
        raise ValueError("window out of range")
    return {
        "start": _boundary_node(prefix, levels, start_minute),
        "end": _boundary_node(prefix, levels, end_minute),
    }


# ---------------------------------------------------------------------------
# 复核(稽核员侧,纯函数,不依赖服务端数据)
# ---------------------------------------------------------------------------

def _is_hex_hash(value) -> bool:
    return (isinstance(value, str) and len(value) == HASH_LEN * 2
            and all(c in _HEXDIGITS for c in value))


def _root_from_path(k: int, trips: int, net_kg: int, path: Sequence[str]) -> bytes:
    """由边界值与认证路径重算树根。材料非法时抛 ProofError。"""
    if not 0 <= k < TREE_LEAVES:
        raise ProofError(f"leaf index {k} out of range")
    if len(path) != TREE_DEPTH:
        raise ProofError(f"path length {len(path)} != {TREE_DEPTH}")
    try:
        cur = leaf_hash(k, trips, net_kg)
    except (struct.error, OverflowError) as exc:
        raise ProofError(f"bad boundary value: {exc}") from exc
    idx = k
    for item in path:
        if not _is_hex_hash(item):
            raise ProofError("path element is not a 32-byte hex hash")
        sib = bytes.fromhex(item)
        cur = node_hash(cur, sib) if idx & 1 == 0 else node_hash(sib, cur)
        idx >>= 1
    return cur


def verify_window_proof(
    *,
    weighhouse: str,
    day: str,
    version: int,
    digest: str,
    start_minute: int,
    end_minute: int,
    trip_count: int,
    net_kg: int,
    proof: dict,
) -> dict:
    """复核时窗凭证。只用:留存回执(磅房/日期/版号/摘要)、待核时窗、
    待核的两项合计、凭证本身。不访问任何服务端状态。

    返回 {"valid": bool, "checks": {...}, "error": str|None,
          "computed": {...}}。
    """
    checks: dict[str, bool] = {}
    computed: dict[str, int] = {}

    # 1. 回执字段形态
    checks["receipt_fields"] = (
        isinstance(weighhouse, str) and 0 < len(weighhouse) <= 128
        and isinstance(day, str) and len(day) == 10
        and isinstance(version, int) and not isinstance(version, bool)
        and version >= 1
        and _is_hex_hash(digest)
    )

    # 2. 时窗边界: 0 <= s <= e <= 1440,按分钟对齐(整数分钟)
    checks["window_bounds"] = (
        isinstance(start_minute, int) and isinstance(end_minute, int)
        and not isinstance(start_minute, bool) and not isinstance(end_minute, bool)
        and 0 <= start_minute <= end_minute <= MINUTES_PER_DAY
    )

    # 3. 凭证形态: 两个边界节点,k 必须等于时窗起止,路径长度/哈希形态合法
    s_node = e_node = None
    shape_ok = False
    if isinstance(proof, dict):
        try:
            s_node = proof["start"]
            e_node = proof["end"]
            shape_ok = (
                isinstance(s_node, dict) and isinstance(e_node, dict)
                and s_node.get("k") == start_minute
                and e_node.get("k") == end_minute
                and isinstance(s_node.get("trips"), int)
                and isinstance(s_node.get("net_kg"), int)
                and isinstance(e_node.get("trips"), int)
                and isinstance(e_node.get("net_kg"), int)
                and not isinstance(s_node.get("trips"), bool)
                and not isinstance(e_node.get("trips"), bool)
                and s_node.get("trips") >= 0 and s_node.get("net_kg") >= 0
                and e_node.get("trips") >= 0 and e_node.get("net_kg") >= 0
                and isinstance(s_node.get("path"), list)
                and isinstance(e_node.get("path"), list)
                and len(s_node["path"]) == TREE_DEPTH
                and len(e_node["path"]) == TREE_DEPTH
                and all(_is_hex_hash(h) for h in s_node["path"])
                and all(_is_hex_hash(h) for h in e_node["path"])
            )
        except (KeyError, TypeError, AttributeError):
            shape_ok = False
    checks["proof_shape"] = shape_ok

    # 4. 两条认证路径必须收敛到同一树根
    root = None
    if checks["window_bounds"] and checks["proof_shape"]:
        try:
            root_s = _root_from_path(start_minute, s_node["trips"],
                                     s_node["net_kg"], s_node["path"])
            root_e = _root_from_path(end_minute, e_node["trips"],
                                     e_node["net_kg"], e_node["path"])
            checks["paths_converge"] = root_s == root_e
            if checks["paths_converge"]:
                root = root_s
        except ProofError:
            checks["paths_converge"] = False
    else:
        checks["paths_converge"] = False

    # 5. 树根必须落入留存回执的校验摘要
    if root is not None and checks["receipt_fields"]:
        try:
            checks["receipt_digest"] = (
                receipt_digest(weighhouse, day, version, root) == digest
            )
        except (ValueError, struct.error, UnicodeEncodeError):
            checks["receipt_digest"] = False
    else:
        checks["receipt_digest"] = False

    # 6. 两项合计 = P[e] - P[s],且非负
    if checks["proof_shape"]:
        d_trips = e_node["trips"] - s_node["trips"]
        d_net = e_node["net_kg"] - s_node["net_kg"]
        computed["trip_count"] = d_trips
        computed["net_kg"] = d_net
        checks["totals_match"] = (
            d_trips >= 0 and d_net >= 0
            and d_trips == trip_count and d_net == net_kg
        )
    else:
        checks["totals_match"] = False

    valid = all(checks.values())
    error = None if valid else "failed checks: " + ", ".join(
        name for name, ok in checks.items() if not ok)
    return {"valid": valid, "checks": checks, "error": error,
            "computed": computed}
