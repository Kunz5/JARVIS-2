"""In-process event bus. Subscribers get bounded queues; slow subscribers drop, never block."""
from __future__ import annotations

import queue
import threading
import time
from typing import Any, Callable


class EventBus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queues: list[queue.Queue] = []
        self._listeners: list[Callable[[str, dict], None]] = []

    def subscribe(self, maxsize: int = 500) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=maxsize)
        with self._lock:
            self._queues.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._queues:
                self._queues.remove(q)

    def listen(self, fn: Callable[[str, dict], None]) -> None:
        with self._lock:
            self._listeners.append(fn)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._queues)

    def publish(self, type_: str, data: dict[str, Any] | None = None) -> None:
        evt = {"type": type_, "ts": time.time(), "data": data or {}}
        with self._lock:
            queues = list(self._queues)
            listeners = list(self._listeners)
        for q in queues:
            try:
                q.put_nowait(evt)
            except queue.Full:
                pass
        for fn in listeners:
            try:
                fn(type_, evt["data"])
            except Exception:  # a listener must never break publishing
                pass
