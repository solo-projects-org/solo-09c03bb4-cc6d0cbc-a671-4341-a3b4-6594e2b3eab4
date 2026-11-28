"""稽核员离线复核工具:只用留存回执 + 待核时窗 + 凭证验证两项合计。

用法:
    python3 scripts/verify_proof.py --receipt receipt.json --proof window.json

* receipt.json : 发布时留存的回执(至少含 weighhouse/day/version/digest),
  即发布接口或回执查询接口返回的单条回执对象。
* window.json  : 出证接口 GET .../window 的完整响应(含时窗、两项合计与
  凭证);也可以直接传入 POST /api/verify 的请求体。

退出码: 0 = 复核通过, 1 = 复核不通过, 2 = 输入文件/格式错误。
仅依赖标准库与本仓库 app/merkle.py,不需要服务端在线。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.merkle import verify_window_proof  # noqa: E402
from app.timeutil import TimeParseError, parse_hhmm  # noqa: E402


def _load_json(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot read {path}: {exc}", file=sys.stderr)
        raise SystemExit(2)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="离线复核:留存回执 + 待核时窗 + 凭证 -> 两项合计是否可信")
    ap.add_argument("--receipt", required=True, help="留存回执 JSON 文件")
    ap.add_argument("--proof", required=True,
                    help="出证响应 JSON 文件(或 /api/verify 请求体)")
    args = ap.parse_args(argv)

    receipt = _load_json(args.receipt)
    doc = _load_json(args.proof)

    if "receipt" in doc:  # 直接给了 /api/verify 请求体
        body = doc
        receipt = body["receipt"]
    else:  # 出证接口响应: 取时窗、合计与凭证,回执以留存件为准
        try:
            body = {
                "receipt": receipt,
                "window": doc["window"],
                "trip_count": doc["trip_count"],
                "net_kg": doc["net_kg"],
                "proof": doc["proof"],
            }
        except KeyError as exc:
            print(f"error: proof file missing field {exc}", file=sys.stderr)
            return 2

    try:
        window = body["window"]
        if "start_minute" in window and "end_minute" in window:
            start_minute = int(window["start_minute"])
            end_minute = int(window["end_minute"])
        else:
            start_minute = parse_hhmm(window["start"])
            end_minute = parse_hhmm(window["end"], allow_end_of_day=True)
    except (KeyError, TimeParseError, TypeError, ValueError) as exc:
        print(f"error: bad window in proof file: {exc}", file=sys.stderr)
        return 2

    result = verify_window_proof(
        weighhouse=receipt.get("weighhouse"),
        day=receipt.get("day"),
        version=receipt.get("version"),
        digest=receipt.get("digest"),
        start_minute=start_minute,
        end_minute=end_minute,
        trip_count=body.get("trip_count"),
        net_kg=body.get("net_kg"),
        proof=body.get("proof"),
    )

    print(f"回执: {receipt.get('weighhouse')} {receipt.get('day')} "
          f"v{receipt.get('version')} digest={str(receipt.get('digest'))[:16]}…")
    print(f"时窗: [{window.get('start')}, {window.get('end')})  "
          f"申报: 车次={body.get('trip_count')} 净重={body.get('net_kg')}")
    for name, ok in result["checks"].items():
        print(f"  [{'ok' if ok else 'FAIL'}] {name}")
    if result["computed"]:
        print(f"  凭证实算: 车次={result['computed'].get('trip_count')} "
              f"净重={result['computed'].get('net_kg')}")
    if result["valid"]:
        print("VALID: 复核通过")
        return 0
    print(f"INVALID: 复核不通过 ({result['error']})")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
