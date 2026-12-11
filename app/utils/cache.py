"""Lightweight thread-safe in-memory TTL cache for read-heavy dashboard endpoints."""

import threading
import time
from typing import Any, Callable, TypeVar

T = TypeVar("T")

_LOCK = threading.Lock()
_STORE: dict[str, tuple[float, Any]] = {}


def cached(key: str, ttl_seconds: float, loader: Callable[[], T]) -> T:
    """Return a cached value when fresh, otherwise call `loader()` and cache it."""
    now = time.monotonic()
    with _LOCK:
        hit = _STORE.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]

    value = loader()
    with _LOCK:
        _STORE[key] = (time.monotonic() + ttl_seconds, value)
    return value


def invalidate(prefix: str = "") -> None:
    """Drop cached entries matching `prefix` (or all entries if empty)."""
    with _LOCK:
        if not prefix:
            _STORE.clear()
            return
        for k in [k for k in _STORE if k.startswith(prefix)]:
            _STORE.pop(k, None)
