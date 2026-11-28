#!/usr/bin/env python3
"""端到端演示:发布 -> 留存回执 -> 出证 -> 在线复核 -> 离线复核。

前置: 服务已在 BASE(默认 http://127.0.0.1:8000)运行。
用法: python3 scripts/demo.py [BASE] [--out DIR]
仅依赖标准库。
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") \
    else "http://127.0.0.1:8000"
OUT = Path("examples/out")
if "--out" in sys.argv:
    OUT = Path(sys.argv[sys.argv.index("--out") + 1])

WH, DAY = "weighhouse-01", "2026-11-28"


def call(method: str, path: str, payload=None) -> dict:
    req = urllib.request.Request(
        BASE + path,
        method=method,
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


def main() -> int:
    # 1) 磅房整批提交并发布(若该日已有版本,则自动成为新版)
    slips = [
        {"ticket_no": "T-0001", "weighed_at": f"{DAY}T07:58:12Z", "net_kg": 12480},
        {"ticket_no": "T-0002", "weighed_at": f"{DAY}T08:05:41Z", "net_kg": 9870},
        {"ticket_no": "T-0003", "weighed_at": f"{DAY}T08:23:03Z", "net_kg": 15230},
        {"ticket_no": "T-0004", "weighed_at": f"{DAY}T09:30:00Z", "net_kg": 6410},
        {"ticket_no": "T-0005", "weighed_at": f"{DAY}T09:30:59Z", "net_kg": 11005},
        {"ticket_no": "T-0006", "weighed_at": f"{DAY}T23:59:10Z", "net_kg": 8800},
    ]
    receipt = call("POST", f"/api/weighhouses/{WH}/days/{DAY}/batches",
                   {"slips": slips})
    print("== 发布回执 ==")
    print(json.dumps(receipt, ensure_ascii=False, indent=2))

    # 2) 承运方出证: 时段 [08:00, 09:30) 左闭右开
    window = call("GET", f"/api/weighhouses/{WH}/days/{DAY}/window"
                         f"?start=08:00&end=09:30&version={receipt['version']}")
    print("\n== 时窗出证 [08:00, 09:30) ==")
    print(json.dumps({k: v for k, v in window.items() if k != "proof"},
                     ensure_ascii=False, indent=2))
    print(f"凭证路径哈希数: "
          f"{len(window['proof']['start']['path'])}+"
          f"{len(window['proof']['end']['path'])} "
          f"(日档 1440 分钟 -> 对数级)")

    # 3) 稽核员在线复核(无状态端点,只用回执+时窗+凭证)
    verify_body = {
        "receipt": {k: receipt[k] for k in
                    ("weighhouse", "day", "version", "digest")},
        "window": {"start": "08:00", "end": "09:30"},
        "trip_count": window["trip_count"],
        "net_kg": window["net_kg"],
        "proof": window["proof"],
    }
    result = call("POST", "/api/verify", verify_body)
    print("\n== 在线复核 ==")
    print(json.dumps(result, ensure_ascii=False, indent=2))

    # 4) 稽核员离线复核(留存回执 + 凭证文件)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT / "window.json").write_text(
        json.dumps(window, ensure_ascii=False, indent=2), encoding="utf-8")
    cli = Path(__file__).with_name("verify_proof.py")
    proc = subprocess.run(
        [sys.executable, str(cli), "--receipt", str(OUT / "receipt.json"),
         "--proof", str(OUT / "window.json")],
        capture_output=True, text=True)
    print("\n== 离线复核(scripts/verify_proof.py) ==")
    print(proc.stdout.strip())
    if proc.returncode != 0:
        print(proc.stderr, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
