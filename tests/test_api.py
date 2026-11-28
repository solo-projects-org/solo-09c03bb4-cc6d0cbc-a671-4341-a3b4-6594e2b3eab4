"""端到端自测:发布、回执、出证、复核、版本与失败语义。"""

from __future__ import annotations

import json
import random
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
WH = "weighhouse-01"
DAY = "2026-11-28"


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def slip(ticket, hh, mm, net, day=DAY, tz="Z"):
    return {"ticket_no": ticket,
            "weighed_at": f"{day}T{hh:02d}:{mm:02d}:00{tz}",
            "net_kg": net}


def publish(client, slips, wh=WH, day=DAY):
    return client.post(f"/api/weighhouses/{wh}/days/{day}/batches",
                       json={"slips": slips})


def get_window(client, start, end, wh=WH, day=DAY, version=None):
    params = {"start": start, "end": end}
    if version is not None:
        params["version"] = version
    return client.get(f"/api/weighhouses/{wh}/days/{day}/window",
                      params=params)


def verify(client, receipt, start, end, trip_count, net_kg, proof):
    body = {
        "receipt": {k: receipt[k]
                    for k in ("weighhouse", "day", "version", "digest")},
        "window": {"start": start, "end": end},
        "trip_count": trip_count,
        "net_kg": net_kg,
        "proof": proof,
    }
    return client.post("/api/verify", json=body)


def verify_window_response(client, receipt, wresp):
    """用出证响应直接复核,返回 /api/verify 的 JSON。"""
    return verify(client, receipt,
                  wresp["window"]["start"], wresp["window"]["end"],
                  wresp["trip_count"], wresp["net_kg"], wresp["proof"])


# ---------------------------------------------------------------------------
# 发布与回执
# ---------------------------------------------------------------------------

def test_publish_returns_receipt(client):
    r = publish(client, [slip("A1", 8, 5, 1000), slip("A2", 9, 15, 2000)])
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert receipt["weighhouse"] == WH
    assert receipt["day"] == DAY
    assert receipt["version"] == 1
    assert len(receipt["digest"]) == 64
    assert len(receipt["tree_root"]) == 64
    assert receipt["slip_count"] == 2
    assert receipt["net_kg_total"] == 3000

    r = client.get(f"/api/weighhouses/{WH}/days/{DAY}/receipts")
    assert r.status_code == 200
    receipts = r.json()["receipts"]
    assert len(receipts) == 1
    assert receipts[0]["digest"] == receipt["digest"]


def test_timezone_offset_normalized_to_utc(client):
    # +08:00 的 08:30 即 UTC 00:30,落在同一 UTC 日
    r = publish(client, [slip("TZ1", 8, 30, 500, tz="+08:00")])
    assert r.status_code == 201, r.text
    w = get_window(client, "00:00", "01:00")
    assert w.json()["trip_count"] == 1
    assert w.json()["net_kg"] == 500


def test_naive_weighed_at_rejected(client):
    bad = {"ticket_no": "N1", "weighed_at": f"{DAY}T08:00:00", "net_kg": 1}
    r = publish(client, [bad])
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# 出证与复核
# ---------------------------------------------------------------------------

def test_window_totals_and_proof_verify(client):
    slips = [slip("A1", 7, 58, 12480), slip("A2", 8, 5, 9870),
             slip("A3", 8, 23, 15230), slip("A4", 9, 30, 6410),
             slip("A5", 9, 30, 11005), slip("A6", 23, 59, 8800)]
    receipt = publish(client, slips).json()

    # [08:00, 09:30) 左闭右开: 含 A2、A3;不含 09:30 的 A4、A5
    w = get_window(client, "08:00", "09:30").json()
    assert w["trip_count"] == 2
    assert w["net_kg"] == 9870 + 15230
    # 凭证规模: 两条对数级路径
    assert len(w["proof"]["start"]["path"]) == 11
    assert len(w["proof"]["end"]["path"]) == 11

    v = verify_window_response(client, receipt, w)
    assert v.status_code == 200
    assert v.json()["valid"] is True, v.text

    # 边界: [09:30, 10:00) 含同一分钟内的两车次
    w2 = get_window(client, "09:30", "10:00").json()
    assert w2["trip_count"] == 2
    assert w2["net_kg"] == 6410 + 11005
    assert verify_window_response(client, receipt, w2).json()["valid"]


def test_full_day_window(client):
    slips = [slip(f"F{i}", i // 60, i % 60, 100 + i) for i in range(0, 1440, 37)]
    receipt = publish(client, slips).json()
    w = get_window(client, "00:00", "24:00").json()
    assert w["trip_count"] == len(slips)
    assert w["net_kg"] == sum(s["net_kg"] for s in slips)
    assert verify_window_response(client, receipt, w).json()["valid"]


def test_empty_window_verifies(client):
    publish(client, [slip("E1", 3, 0, 100)])
    receipt = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts").json()["receipts"][0]
    # 空窗: 该时段没有任何车次
    w = get_window(client, "12:00", "13:00").json()
    assert w["trip_count"] == 0 and w["net_kg"] == 0
    v = verify_window_response(client, receipt, w).json()
    assert v["valid"] is True, v


def test_zero_length_window_verifies(client):
    publish(client, [slip("Z1", 8, 0, 100)])
    receipt = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts").json()["receipts"][0]
    w = get_window(client, "08:00", "08:00").json()
    assert w["trip_count"] == 0 and w["net_kg"] == 0
    assert verify_window_response(client, receipt, w).json()["valid"]


def test_empty_day_publishes_and_verifies(client):
    # 空批: 整日清零更正也能发布、出证、复核
    receipt = publish(client, []).json()
    assert receipt["slip_count"] == 0
    w = get_window(client, "00:00", "24:00").json()
    assert w["trip_count"] == 0 and w["net_kg"] == 0
    assert verify_window_response(client, receipt, w).json()["valid"]


# ---------------------------------------------------------------------------
# 版本与更正
# ---------------------------------------------------------------------------

def test_correction_new_version_old_still_verifiable(client):
    publish(client, [slip("V1", 8, 0, 1000)])
    r1 = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts?version=1"
    ).json()["receipts"][0]
    w1 = get_window(client, "08:00", "09:00", version=1).json()
    assert w1["trip_count"] == 1 and w1["net_kg"] == 1000

    # 整日更正 -> 新版;同一单号允许在新版中再次出现
    publish(client, [slip("V1", 8, 0, 1500), slip("V2", 8, 30, 700)])
    receipts = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts").json()["receipts"]
    assert [r["version"] for r in receipts] == [1, 2]

    # 默认取最新版
    w_latest = get_window(client, "08:00", "09:00").json()
    assert w_latest["version"] == 2
    assert w_latest["trip_count"] == 2 and w_latest["net_kg"] == 2200

    # 原版仍可出证、复核
    w1_again = get_window(client, "08:00", "09:00", version=1).json()
    assert w1_again["trip_count"] == 1 and w1_again["net_kg"] == 1000
    assert verify_window_response(client, r1, w1_again).json()["valid"]

    # 新版复核用新回执;旧回执验不过新版凭证
    r2 = [r for r in receipts if r["version"] == 2][0]
    assert verify_window_response(client, r2, w_latest).json()["valid"]
    assert not verify_window_response(client, r1, w_latest).json()["valid"]


def test_failed_publish_keeps_previous_version(client):
    publish(client, [slip("P1", 8, 0, 1000)])

    # 批内单号重复 -> 409
    r = publish(client, [slip("DUP", 9, 0, 1), slip("DUP", 9, 1, 2)])
    assert r.status_code == 409
    # 过磅时刻不在该 UTC 日 -> 400
    r = publish(client, [slip("OUT", 8, 0, 1, day="2026-11-29")])
    assert r.status_code == 400
    # 净重为负 -> 422
    bad = {"ticket_no": "NEG", "weighed_at": f"{DAY}T08:00:00Z", "net_kg": -5}
    r = publish(client, [bad])
    assert r.status_code == 422

    # 原版照常供数: 仍只有 v1,窗口数据不变
    receipts = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts").json()["receipts"]
    assert len(receipts) == 1
    w = get_window(client, "08:00", "09:00").json()
    assert w["version"] == 1 and w["trip_count"] == 1 and w["net_kg"] == 1000


# ---------------------------------------------------------------------------
# 发布与查询交错: 未发布版不可见、写入暂停时读可用、出证快照一致
# ---------------------------------------------------------------------------

def _run_with_timeout(fn, timeout=10.0):
    """在子线程执行 fn 并限时返回;超时(被写阻塞)即断言失败。"""
    box: dict = {}

    def run():
        try:
            box["r"] = fn()
        except Exception as exc:  # pragma: no cover - 失败路径
            box["e"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), "读操作未在写入恢复前完成(被写事务阻塞)"
    if "e" in box:
        raise box["e"]
    return box["r"]


def test_reads_served_while_write_paused_and_unpublished_hidden(client):
    r1 = publish(client, [slip("A1", 8, 5, 1000)]).json()
    db = client.app.state.db

    # 模拟"写入暂停": 写锁被持有,新版(v2)行已插入但事务未提交
    db._lock.acquire()
    db._conn.execute("BEGIN IMMEDIATE")
    db._conn.execute(
        "INSERT INTO versions (weighhouse, day, version, tree_root, digest,"
        " slip_count, net_total, published_at)"
        " VALUES (?, ?, 2, ?, ?, 1, 2222, ?)",
        (WH, DAY, "0" * 64, "1" * 64, "2026-11-28T10:00:00+00:00"))
    try:
        # 写入恢复前,已发布版的回执与凭证查询必须能完成
        receipts = _run_with_timeout(
            lambda: client.get(
                f"/api/weighhouses/{WH}/days/{DAY}/receipts")
        ).json()["receipts"]
        assert [r["version"] for r in receipts] == [1]  # 未提交版不可见

        # 指定未发布版号查回执 / 出证均 404
        assert _run_with_timeout(
            lambda: client.get(
                f"/api/weighhouses/{WH}/days/{DAY}/receipts?version=2")
        ).status_code == 404
        assert _run_with_timeout(
            lambda: get_window(client, "08:00", "09:00", version=2)
        ).status_code == 404

        # 默认出证仍取最近已发布版(v1),且凭证复核通过
        w = _run_with_timeout(lambda: get_window(client, "08:00", "09:00"))
        assert w.status_code == 200
        body = w.json()
        assert body["version"] == 1 and body["digest"] == r1["digest"]
        assert body["trip_count"] == 1 and body["net_kg"] == 1000
        assert verify_window_response(client, r1, body).json()["valid"]
    finally:
        # 写入恢复: 事务回滚(发布失败),写锁释放
        db._conn.rollback()
        db._lock.release()

    # 回滚后: 未提交版不留痕迹,原版继续供数
    receipts = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts").json()["receipts"]
    assert [r["version"] for r in receipts] == [1]
    assert client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts?version=2"
    ).status_code == 404

    # 真正发布 v2 成功后: 后续默认出证取新版,旧版仍可出证复核
    r2 = publish(client, [slip("B1", 8, 30, 2222)]).json()
    assert r2["version"] == 2
    w = get_window(client, "08:00", "09:00").json()
    assert w["version"] == 2 and w["net_kg"] == 2222
    w1 = get_window(client, "08:00", "09:00", version=1).json()
    assert w1["version"] == 1 and w1["net_kg"] == 1000
    assert verify_window_response(client, r1, w1).json()["valid"]


def test_window_snapshot_isolated_from_mid_query_commit(client, monkeypatch):
    """新版恰好在一次出证的两条查询之间提交: 本次出证仍完整取自旧版。"""
    from app.merkle import (build_levels, prefix_aggregates, receipt_digest,
                            tree_root)

    r1 = publish(client, [slip("A1", 8, 5, 1000)]).json()
    db = client.app.state.db

    # 预构造 v2 的承诺材料(与 publish_batch 内逻辑一致)
    buckets2 = [[0, 0] for _ in range(1440)]
    buckets2[8 * 60 + 30] = [1, 2222]
    root2 = tree_root(build_levels(prefix_aggregates(buckets2)))

    def commit_v2():
        def mc(version):
            return (root2.hex(),
                    receipt_digest(WH, DAY, version, root2), 2222)
        return db.publish(WH, DAY,
                          [("B1", f"{DAY}T08:30:00+00:00", 8 * 60 + 30, 2222)],
                          mc)

    # 钩子: 在快照读取"版本行"之后、读取"分钟桶"之前提交 v2
    orig_select_buckets = db._select_buckets
    fired = []

    def spy(conn, version_id):
        if not fired:
            fired.append(True)
            commit_v2()
        return orig_select_buckets(conn, version_id)

    monkeypatch.setattr(db, "_select_buckets", spy)

    w = get_window(client, "08:00", "09:00").json()
    assert fired, "测试钩子未触发"
    # 快照建立于 v2 提交之前: 版号/摘要/合计/凭证全部来自 v1
    assert w["version"] == 1
    assert w["digest"] == r1["digest"]
    assert (w["trip_count"], w["net_kg"]) == (1, 1000)
    assert verify_window_response(client, r1, w).json()["valid"]

    # 下一次默认出证: 取已发布的新版 v2
    w2 = get_window(client, "08:00", "09:00").json()
    assert w2["version"] == 2
    assert (w2["trip_count"], w2["net_kg"]) == (1, 2222)


def test_proofs_consistent_while_publishing_concurrently(tmp_path):
    """并发发布压力下: 每次出证的版号/摘要/合计/凭证必来自同一已提交版。"""
    app = create_app(str(tmp_path / "race.db"))
    with TestClient(app) as client:
        r1 = publish(client, [slip("S0", 8, 0, 100)]).json()

    errors: list[str] = []
    done = threading.Event()

    def writer():
        with TestClient(app) as c:
            for i in range(1, 9):
                r = publish(c, [slip(f"W{i}", 8, i, 100 * (i + 1))])
                if r.status_code != 201:
                    errors.append(f"publish v{i + 1}: {r.status_code}")
        done.set()

    def reader():
        with TestClient(app) as c:
            while not done.is_set():
                # 默认出证: 取最近已发布版
                w = get_window(c, "08:00", "09:00")
                if w.status_code != 200:
                    errors.append(f"window: {w.status_code}")
                    continue
                body = w.json()
                # 1) 版号/摘要/合计/凭证自洽: 用响应自带回执复核须通过
                v = verify_window_response(c, body, body).json()
                if not v["valid"]:
                    errors.append(f"torn proof v{body['version']}: "
                                  f"{v['error']}")
                # 2) 版号↔摘要须与已发布回执一致(已发布版回执不可变)
                rr = c.get(f"/api/weighhouses/{WH}/days/{DAY}/receipts"
                           f"?version={body['version']}")
                if rr.status_code != 200:
                    errors.append(f"receipt v{body['version']}: "
                                  f"{rr.status_code}")
                elif rr.json()["receipts"][0]["digest"] != body["digest"]:
                    errors.append(f"digest mismatch v{body['version']}")
                # 3) 已发布旧版始终可出证复核
                w1 = get_window(c, "08:00", "09:00", version=1).json()
                if not verify_window_response(c, r1, w1).json()["valid"]:
                    errors.append("v1 proof broken during concurrent publish")

    threads = ([threading.Thread(target=writer)]
               + [threading.Thread(target=reader) for _ in range(2)])
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert all(not t.is_alive() for t in threads), "并发用例超时"
    assert not errors, "; ".join(errors[:5])

    # 收尾: 9 个版本全部已发布,默认出证取最新版
    with TestClient(app) as c:
        receipts = c.get(
            f"/api/weighhouses/{WH}/days/{DAY}/receipts").json()["receipts"]
        assert [r["version"] for r in receipts] == list(range(1, 10))
        assert get_window(c, "08:00", "09:00").json()["version"] == 9


# ---------------------------------------------------------------------------
# 篡改与误用必须复核失败
# ---------------------------------------------------------------------------

@pytest.fixture()
def published(client):
    receipt = publish(client, [slip("T1", 8, 5, 9870),
                               slip("T2", 8, 23, 15230)]).json()
    w = get_window(client, "08:00", "09:00").json()
    return receipt, w


def test_tampered_path_hash_fails(client, published):
    receipt, w = published
    bad = json.loads(json.dumps(w["proof"]))
    h = bad["start"]["path"][0]
    bad["start"]["path"][0] = ("0" if h[0] != "0" else "1") + h[1:]
    v = verify(client, receipt, "08:00", "09:00",
               w["trip_count"], w["net_kg"], bad).json()
    assert not v["valid"]


def test_tampered_claimed_totals_fail(client, published):
    receipt, w = published
    v = verify(client, receipt, "08:00", "09:00",
               w["trip_count"] + 1, w["net_kg"], w["proof"]).json()
    assert not v["valid"]
    v = verify(client, receipt, "08:00", "09:00",
               w["trip_count"], w["net_kg"] + 1, w["proof"]).json()
    assert not v["valid"]


def test_wrong_window_for_proof_fails(client, published):
    receipt, w = published
    v = verify(client, receipt, "08:00", "10:00",
               w["trip_count"], w["net_kg"], w["proof"]).json()
    assert not v["valid"]


def test_wrong_receipt_fails(client, published):
    receipt, w = published
    bad_receipt = dict(receipt, version=receipt["version"] + 1)
    v = verify(client, bad_receipt, "08:00", "09:00",
               w["trip_count"], w["net_kg"], w["proof"]).json()
    assert not v["valid"]
    bad_digest = dict(receipt, digest="0" * 64)
    v = verify(client, bad_digest, "08:00", "09:00",
               w["trip_count"], w["net_kg"], w["proof"]).json()
    assert not v["valid"]


def test_truncated_path_fails(client, published):
    receipt, w = published
    bad = json.loads(json.dumps(w["proof"]))
    bad["end"]["path"] = bad["end"]["path"][:-1]
    v = verify(client, receipt, "08:00", "09:00",
               w["trip_count"], w["net_kg"], bad).json()
    assert not v["valid"]


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------

def test_window_param_validation(client):
    publish(client, [slip("W1", 8, 0, 100)])
    assert get_window(client, "8:00", "09:00").status_code == 400
    assert get_window(client, "08:00", "24:01").status_code == 400
    assert get_window(client, "ab:cd", "09:00").status_code == 400
    assert get_window(client, "09:00", "08:00").status_code == 400
    assert get_window(client, "08:00", "09:00", version=99).status_code == 404
    assert get_window(client, "08:00", "09:00",
                      day="2026-11-29").status_code == 404
    assert get_window(client, "08:00", "24:00").status_code == 200


# ---------------------------------------------------------------------------
# 随机化交叉验证: 窗口合计 == 暴力统计,且凭证复核通过
# ---------------------------------------------------------------------------

def test_randomized_windows_against_bruteforce(client):
    rng = random.Random(20261128)
    slips = [slip(f"R{i:04d}", rng.randrange(24), rng.randrange(60),
                  rng.randrange(1, 20000)) for i in range(300)]
    receipt = publish(client, slips).json()

    def brute(s, e):
        sel = [x for x in slips
               if s <= int(x["weighed_at"][11:13]) * 60
               + int(x["weighed_at"][14:16]) < e]
        return len(sel), sum(x["net_kg"] for x in sel)

    for _ in range(30):
        s = rng.randrange(0, 1440)
        e = rng.randrange(s, 1441)
        fmt = lambda m: "24:00" if m == 1440 else f"{m // 60:02d}:{m % 60:02d}"
        w = get_window(client, fmt(s), fmt(e)).json()
        exp_trips, exp_net = brute(s, e)
        assert (w["trip_count"], w["net_kg"]) == (exp_trips, exp_net)
        v = verify_window_response(client, receipt, w).json()
        assert v["valid"], (s, e, v)


# ---------------------------------------------------------------------------
# 离线复核 CLI
# ---------------------------------------------------------------------------

def test_offline_cli_verify(client, tmp_path):
    receipt = publish(client, [slip("C1", 8, 5, 9870),
                               slip("C2", 8, 23, 15230)]).json()
    w = get_window(client, "08:00", "09:00").json()
    receipt_file = tmp_path / "receipt.json"
    window_file = tmp_path / "window.json"
    receipt_file.write_text(json.dumps(receipt), encoding="utf-8")
    window_file.write_text(json.dumps(w), encoding="utf-8")

    cli = ROOT / "scripts" / "verify_proof.py"
    proc = subprocess.run(
        [sys.executable, str(cli), "--receipt", str(receipt_file),
         "--proof", str(window_file)],
        capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "VALID" in proc.stdout

    # 篡改申报合计 -> 退出码 1
    w_bad = json.loads(json.dumps(w))
    w_bad["net_kg"] += 1
    window_file.write_text(json.dumps(w_bad), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(cli), "--receipt", str(receipt_file),
         "--proof", str(window_file)],
        capture_output=True, text=True)
    assert proc.returncode == 1
    assert "INVALID" in proc.stdout
