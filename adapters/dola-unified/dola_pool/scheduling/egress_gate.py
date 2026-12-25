"""按出口限制上游提交频率，但不占用整段生成任务的锁。"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable


class EgressSubmitGate:
    """每个出口独立节流；只在提交前的短窗口内串行。"""

    def __init__(self, *, clock: Callable[[], float] | None = None,
                 sleeper: Callable[[float], None] | None = None):
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._map_lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._last_submit: dict[str, float] = {}

    def wait(self, egress: str, interval_seconds: float) -> float:
        """等待到该出口允许下一次提交，返回实际等待秒数。"""
        interval = max(0.0, float(interval_seconds or 0))
        if interval <= 0:
            return 0.0
        key = (egress or "direct").strip() or "direct"
        with self._map_lock:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            now = self._clock()
            previous = self._last_submit.get(key)
            wait = max(0.0, previous + interval - now) if previous is not None else 0.0
            if wait:
                self._sleep(wait)
                now = self._clock()
            self._last_submit[key] = now
            return wait
