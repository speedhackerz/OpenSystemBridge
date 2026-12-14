"""Thread-safe in-memory storage for collector results.

"""

from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable


class Store:
    """Holds the latest result of every enabled collector."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, dict[str, Any]] = {}

    def set(self, name: str, result: dict[str, Any]) -> None:
        """Store one collector result."""
        result = dict(result)
        result.setdefault("ts", time.time())
        result.setdefault("status", "ok")
        result.setdefault("data", {})
        with self._lock:
            self._data[name] = result

    def get(self, name: str) -> dict[str, Any]:
        """Return a copy of one result."""
        with self._lock:
            return copy.deepcopy(self._data.get(name, {"status": "pending", "data": {}, "ts": 0}))

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a copy of all results."""
        with self._lock:
            return copy.deepcopy(self._data)


class Collector:
    """Runs one collector function in its own daemon thread."""

    def __init__(self, name: str, interval: int, function: Callable[[], dict[str, Any]],
                 store: Store) -> None:
        self.name = name
        self.interval = max(1, int(interval))
        self.function = function
        self.store = store
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the collector thread."""
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name=f"collector-{self.name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the collector thread to stop."""
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            started = time.time()
            try:
                result = self.function()
                if not isinstance(result, dict):
                    raise TypeError("collector must return a dictionary")
            except Exception as exc:  # Keep the server alive when one collector fails.
                result = {"status": "error", "data": {}, "error": str(exc)}
            self.store.set(self.name, result)
            elapsed = time.time() - started
            self._stop.wait(max(0.1, self.interval - elapsed))
