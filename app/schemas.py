"""请求/响应模型(Pydantic v2)。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

MAX_SLIPS_PER_BATCH = 100_000
MAX_NET_KG_PER_SLIP = 1_000_000_000  # 单条净重上限(公斤),防御性约束


class SlipIn(BaseModel):
    """单条磅单:唯一单号、过磅时刻(须带时区)、整数公斤净重。"""

    ticket_no: str = Field(min_length=1, max_length=128)
    weighed_at: datetime
    net_kg: int = Field(ge=0, le=MAX_NET_KG_PER_SLIP)

    @field_validator("ticket_no")
    @classmethod
    def _ticket_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("ticket_no must not be blank")
        return v

    @field_validator("weighed_at")
    @classmethod
    def _must_be_tz_aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None or v.utcoffset() is None:
            raise ValueError(
                "weighed_at must carry a timezone (e.g. '...Z' or '+08:00')")
        return v


class BatchSubmission(BaseModel):
    """按 UTC 日整批提交一个磅房的磅单;提交即发布新版。允许空批(整日清零更正)。"""

    slips: list[SlipIn] = Field(default_factory=list,
                                max_length=MAX_SLIPS_PER_BATCH)


class ReceiptRef(BaseModel):
    """稽核员留存的发布回执(复核时只需这四项)。"""

    weighhouse: str = Field(min_length=1, max_length=128)
    day: str = Field(min_length=10, max_length=10)
    version: int = Field(ge=1)
    digest: str = Field(min_length=64, max_length=64)


class WindowRef(BaseModel):
    """待核时窗,"HH:MM" 起止,按分钟对齐,左闭右开;end 可为 "24:00"。"""

    start: str
    end: str


class VerifyRequest(BaseModel):
    """复核请求:留存回执 + 待核时窗 + 两项合计 + 凭证。"""

    receipt: ReceiptRef
    window: WindowRef
    trip_count: int = Field(ge=0)
    net_kg: int = Field(ge=0)
    proof: dict
