"""When a day starts where the user is, in the time zone of this computer.

Python can answer that everywhere but on Windows. There it applies today's clock changes to every
year, so an earlier day is an hour off in a place that has changed its rules since, such as Mexico in 2022.
"""

from __future__ import annotations

import ctypes
import sys
from datetime import UTC, date, datetime, time

if sys.platform == "win32":
    from ctypes import wintypes

    class _SystemTime(ctypes.Structure):
        """The SYSTEMTIME of the Windows API."""

        _fields_ = [
            (name, wintypes.WORD)
            for name in ("year", "month", "weekday", "day", "hour", "minute", "second", "millisecond")
        ]

    def day_start(day: date) -> datetime:
        """The first moment of `day`. Raises OSError or OverflowError for a day the system can't place."""
        local, utc = _SystemTime(day.year, day.month, 0, day.day), _SystemTime()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # The first argument is the time zone, where None is this computer's.
        if not kernel32.TzSpecificLocalTimeToSystemTimeEx(None, ctypes.byref(local), ctypes.byref(utc)):
            raise ctypes.WinError(ctypes.get_last_error())
        return datetime(utc.year, utc.month, utc.day, utc.hour, utc.minute, utc.second, tzinfo=UTC)

else:

    def day_start(day: date) -> datetime:
        """The first moment of `day`. Raises OSError or OverflowError for a day the system can't place."""
        # `astimezone` would be an hour early in Python 3.11 when the clocks go forward at midnight.
        return datetime.fromtimestamp(datetime.combine(day, time()).timestamp(), UTC)
