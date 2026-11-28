#!/usr/bin/env python3
"""发版与查询交错演示:未发布版不可见、默认出证取最新已发布版、
失败发布回滚后原版照常供数、已发布旧版仍可出证复核。

前置: 服务已在 BASE(默认 http://127.0.0.1:8000)运行。
用法: python3 scripts/demo_interleaved.py [BASE]
仅依赖标准库;每步打印实际请求与关键响应,末尾给出结论。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
WH, DAY = "weighhouse-01", "2026-11-29"  # 独立日期,不与 demo.py 的数据混淆
DAY_URL = f"/api/weighhouses/{WH}/days/{DAY}"

failures: list[str] = []


def call(method: str, path: str, payload=None):
    """返回 (status, json_body);4xx/5xx 不抛异常,便于演示 404/409。"""
    req = urllib.request.Request(
        BASE + path,
        method=method,
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        failures.append(label)


def slip(ticket: str, hh: int, mm: int, net: int) -> dict:
    return {"ticket_no": ticket,
            "weighed_at": f"{DAY}T{hh:02d}:{mm:02d}:00Z", "net_kg": net}


def verify_online(receipt: dict, window: dict) -> bool:
    status, body = call("POST", "/api/verify", {
        "receipt": {k: receipt[k]
                    for k in ("weighhouse", "day", "version", "digest")},
        "window": {"start": window["window"]["start"],
                   "end": window["window"]["end"]},
        "trip_count": window["trip_count"],
        "net_kg": window["net_kg"],
        "proof": window["proof"],
    })
    return status == 200 and body.get("valid") is True


def main() -> int:
    print(f"== 0. 目标服务 {BASE}  {WH}/{DAY} ==")

    # 1) 发布 v1
    s, r1 = call("POST", f"{DAY_URL}/batches",
                 {"slips": [slip("A-1", 8, 5, 1000), slip("A-2", 8, 40, 1500)]})
    check("发布 v1", s == 201 and r1["version"] == 1, f"digest={r1.get('digest', '')[:16]}…")

    # 2) 回执列表只含已发布版;默认出证取 v1
    s, body = call("GET", f"{DAY_URL}/receipts")
    versions = [r["version"] for r in body["receipts"]]
    check("回执列表只列已发布版", s == 200 and versions == [1], f"versions={versions}")
    s, w1 = call("GET", f"{DAY_URL}/window?start=08:00&end=09:00")
    check("默认出证取最近已发布版(v1)",
          s == 200 and w1["version"] == 1 and w1["net_kg"] == 2500)
    check("v1 凭证复核通过", verify_online(r1, w1))

    # 3) 查询途中发布 v2(整日更正): 发版成功后默认出证取新版
    s, r2 = call("POST", f"{DAY_URL}/batches",
                 {"slips": [slip("A-1", 8, 5, 1000), slip("A-2", 8, 40, 1500),
                            slip("B-1", 8, 50, 700)]})
    check("更正发布 v2", s == 201 and r2["version"] == 2)
    s, w_def = call("GET", f"{DAY_URL}/window?start=08:00&end=09:00")
    check("发版成功后默认出证取新版(v2)",
          s == 200 and w_def["version"] == 2 and w_def["net_kg"] == 3200)
    check("v2 凭证复核通过", verify_online(r2, w_def))

    # 4) 已发布旧版仍可出证,留存的 v1 回执照常复核
    s, w1_again = call("GET", f"{DAY_URL}/window?start=08:00&end=09:00&version=1")
    check("旧版 v1 仍可出证", s == 200 and w1_again["version"] == 1
          and w1_again["net_kg"] == 2500)
    check("留存 v1 回执 + v1 凭证复核通过", verify_online(r1, w1_again))
    check("v1 回执验不过 v2 凭证(摘要不匹配)", not verify_online(r1, w_def))

    # 5) 指定未发布版号: 查回执 / 出证均 404
    s, _ = call("GET", f"{DAY_URL}/receipts?version=3")
    check("未发布版号查回执 -> 404", s == 404)
    s, _ = call("GET", f"{DAY_URL}/window?start=08:00&end=09:00&version=3")
    check("未发布版号出证 -> 404", s == 404)

    # 6) 失败发布(批内重单号 -> 409)整体回滚,原版继续供数
    s, _ = call("POST", f"{DAY_URL}/batches",
                {"slips": [slip("DUP", 9, 0, 1), slip("DUP", 9, 1, 2)]})
    check("重单号发布被拒(409)", s == 409)
    s, body = call("GET", f"{DAY_URL}/receipts")
    versions = [r["version"] for r in body["receipts"]]
    check("回滚后版本不变", s == 200 and versions == [1, 2], f"versions={versions}")
    s, w_after = call("GET", f"{DAY_URL}/window?start=08:00&end=09:00")
    check("回滚后默认出证仍取 v2", s == 200 and w_after["version"] == 2
          and w_after["net_kg"] == 3200)

    print()
    if failures:
        print(f"FAILED: {len(failures)} 项未通过: {failures}")
        return 1
    print("OK: 发版与查询交错语义全部符合预期")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
