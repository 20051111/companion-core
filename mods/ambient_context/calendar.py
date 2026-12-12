"""Mainland China's 2026 holiday adjustments; other years use weekdays only."""
from __future__ import annotations

from datetime import date
from typing import Literal

DayKind = Literal["workday", "weekend", "holiday"]

# 依据国务院办公厅 2025 年 11 月发布的 2026 年放假安排（国办发明电〔2025〕X 号），
# 如有出入以官方为准。日期范围含首尾两日。
HOLIDAYS_2026 = frozenset(
    date(2026, month, day)
    for month, start, end in ((1, 1, 3), (2, 15, 23), (4, 4, 6), (5, 1, 5),
                              (6, 19, 21), (9, 25, 27), (10, 1, 7))
    for day in range(start, end + 1)
)
MAKEUP_WORKDAYS_2026 = frozenset(
    date(2026, month, day) for month, day in ((1, 4), (2, 14), (2, 28), (5, 9), (9, 20), (10, 10))
)


def is_weekend(local_date: date) -> bool:
    return local_date.weekday() >= 5


def day_kind(local_date: date) -> DayKind:
    if local_date.year == 2026:
        if local_date in MAKEUP_WORKDAYS_2026:
            return "workday"
        if local_date in HOLIDAYS_2026:
            return "holiday"
    return "weekend" if is_weekend(local_date) else "workday"
