"""FastAPI 应用:磅单日档的发布、出证与复核。

端点
----
POST   /api/weighhouses/{wh}/days/{day}/batches   整批提交并发布新版 -> 回执
GET    /api/weighhouses/{wh}/days/{day}/receipts  全部版本回执(?version=N 指定)
GET    /api/weighhouses/{wh}/days/{day}/window    时窗出证(两项合计 + 凭证)
POST   /api/verify                                复核(无状态,只用回执+时窗+凭证)
GET    /health
"""

from __future__ import annotations

import os
from datetime import timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Query

from .db import Database
from .merkle import (
    MINUTES_PER_DAY,
    build_levels,
    build_window_proof,
    prefix_aggregates,
    receipt_digest,
    tree_root,
    verify_window_proof,
)
from .schemas import BatchSubmission, VerifyRequest
from .timeutil import TimeParseError, parse_day, parse_hhmm

DEFAULT_DB_PATH = os.environ.get("WF_DB_PATH", "weighbridge.db")


def create_app(db_path: Optional[str] = None) -> FastAPI:
    db = Database(db_path or DEFAULT_DB_PATH)
    app = FastAPI(
        title="磅单日档核验服务",
        version="1.0.0",
        description="按 UTC 日整批发布磅单,凭版号出证时窗合计,"
                    "稽核员凭留存回执离线复核。",
    )
    app.state.db = db

    # ------------------------------------------------------------------
    # 健康检查
    # ------------------------------------------------------------------

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    # ------------------------------------------------------------------
    # 整批提交并发布新版
    # ------------------------------------------------------------------

    @app.post("/api/weighhouses/{weighhouse}/days/{day}/batches",
              status_code=201)
    def publish_batch(weighhouse: str, day: str,
                      submission: BatchSubmission) -> dict:
        try:
            day_date = parse_day(day)
        except TimeParseError as exc:
            raise HTTPException(400, str(exc))

        # 校验整批:单号批内唯一;过磅时刻落在该 UTC 日内
        seen: set[str] = set()
        normalized: list[tuple[str, str, int, int]] = []
        for slip in submission.slips:
            if slip.ticket_no in seen:
                raise HTTPException(
                    409, f"duplicate ticket_no in batch: {slip.ticket_no!r}")
            seen.add(slip.ticket_no)
            dt_utc = slip.weighed_at.astimezone(timezone.utc)
            if dt_utc.date() != day_date:
                raise HTTPException(
                    400,
                    f"slip {slip.ticket_no!r} weighed_at "
                    f"{dt_utc.isoformat()} is outside UTC day {day}")
            minute = dt_utc.hour * 60 + dt_utc.minute
            normalized.append((slip.ticket_no, dt_utc.isoformat(),
                               minute, slip.net_kg))

        # 分钟桶 -> 前缀聚合 -> Merkle 树(建树在事务外,入库在事务内)
        buckets = [[0, 0] for _ in range(MINUTES_PER_DAY)]
        for _, _, minute, net_kg in normalized:
            buckets[minute][0] += 1
            buckets[minute][1] += net_kg
        prefix = prefix_aggregates(buckets)
        levels = build_levels(prefix)
        root = tree_root(levels)
        net_total = prefix[MINUTES_PER_DAY][1]

        def make_commitment(version: int) -> tuple[str, str, int]:
            # 校验摘要绑定 (磅房, 日期, 版号) 与全天分时数据树根
            return root.hex(), receipt_digest(weighhouse, day, version, root), net_total

        return db.publish(weighhouse, day, normalized, make_commitment)

    # ------------------------------------------------------------------
    # 回执查询
    # ------------------------------------------------------------------

    @app.get("/api/weighhouses/{weighhouse}/days/{day}/receipts")
    def list_receipts(weighhouse: str, day: str,
                      version: Optional[int] = Query(None, ge=1)) -> dict:
        try:
            parse_day(day)
        except TimeParseError as exc:
            raise HTTPException(400, str(exc))
        if version is not None:
            # 只查已发布版:未发布(未提交/已回滚)的版号一律 404
            row = db.get_version(weighhouse, day, version)
            if row is None:
                raise HTTPException(
                    404, f"no receipt for {weighhouse}/{day} v{version}")
            return {"receipts": [row]}
        # 列表只含已发布版
        return {"receipts": db.list_versions(weighhouse, day)}

    # ------------------------------------------------------------------
    # 时窗出证
    # ------------------------------------------------------------------

    @app.get("/api/weighhouses/{weighhouse}/days/{day}/window")
    def window_proof(
        weighhouse: str,
        day: str,
        start: str = Query(..., description="HH:MM,左闭"),
        end: str = Query(..., description="HH:MM 或 24:00,右开"),
        version: Optional[int] = Query(None, ge=1),
    ) -> dict:
        try:
            parse_day(day)
            start_minute = parse_hhmm(start)
            end_minute = parse_hhmm(end, allow_end_of_day=True)
        except TimeParseError as exc:
            raise HTTPException(400, str(exc))
        if start_minute > end_minute:
            raise HTTPException(400, "window start must be <= end")

        # 同一读快照内取版本回执 + 分钟桶:本次出证的版号、摘要、
        # 合计与凭证必然来自同一个已提交版本;默认取最近已发布版。
        snap = db.window_snapshot(weighhouse, day, version)
        if snap is None:
            raise HTTPException(
                404, f"no published version for {weighhouse}/{day}"
                + ("" if version is None else f" v{version}"))
        row, buckets = snap

        prefix = prefix_aggregates(buckets)
        levels = build_levels(prefix)
        proof = build_window_proof(prefix, levels, start_minute, end_minute)
        trip_count = prefix[end_minute][0] - prefix[start_minute][0]
        net_kg = prefix[end_minute][1] - prefix[start_minute][1]

        return {
            "weighhouse": weighhouse,
            "day": day,
            "version": row["version"],
            "digest": row["digest"],
            "window": {
                "start": start,
                "end": end,
                "start_minute": start_minute,
                "end_minute": end_minute,
            },
            "trip_count": trip_count,
            "net_kg": net_kg,
            "proof": proof,
        }

    # ------------------------------------------------------------------
    # 复核(无状态:只用留存回执 + 待核时窗 + 凭证)
    # ------------------------------------------------------------------

    @app.post("/api/verify")
    def verify(request: VerifyRequest) -> dict:
        try:
            parse_day(request.receipt.day)
            start_minute = parse_hhmm(request.window.start)
            end_minute = parse_hhmm(request.window.end,
                                    allow_end_of_day=True)
        except TimeParseError as exc:
            raise HTTPException(400, str(exc))
        return verify_window_proof(
            weighhouse=request.receipt.weighhouse,
            day=request.receipt.day,
            version=request.receipt.version,
            digest=request.receipt.digest,
            start_minute=start_minute,
            end_minute=end_minute,
            trip_count=request.trip_count,
            net_kg=request.net_kg,
            proof=request.proof,
        )

    return app


app = create_app()
