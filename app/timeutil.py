"""时间解析工具(仅标准库,服务端与离线复核工具共用)。"""

from __future__ import annotations

import re
from datetime import date

from .merkle import MINUTES_PER_DAY

_HHMM = re.compile(r"^([0-2][0-9]):([0-5][0-9])$")


class TimeParseError(ValueError):
    """时间参数格式非法。"""


def parse_day(value: str) -> date:
    """解析 UTC 日期 YYYY-MM-DD。"""
    if not isinstance(value, str):
        raise TimeParseError("day must be a YYYY-MM-DD string")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise TimeParseError(f"bad day {value!r}: expect YYYY-MM-DD") from exc


def parse_hhmm(value: str, *, allow_end_of_day: bool = False) -> int:
    """解析 "HH:MM" 为当日分钟数(0..1439)。

    allow_end_of_day=True 时额外接受 "24:00"(=1440),仅用于时窗右端。
    """
    if not isinstance(value, str):
        raise TimeParseError("time must be a HH:MM string")
    m = _HHMM.match(value)
    if not m:
        raise TimeParseError(f"bad time {value!r}: expect HH:MM")
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh == 24 and mm == 0 and allow_end_of_day:
        return MINUTES_PER_DAY
    if hh > 23:
        raise TimeParseError(f"bad time {value!r}: hour out of range")
    return hh * 60 + mm
