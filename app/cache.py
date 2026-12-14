import asyncio
import copy
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional


@dataclass
class _LoopState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    inflight: dict[str, asyncio.Future[Any]] = field(default_factory=dict)


def _consume_future_exception(fut: asyncio.Future[Any]) -> None:
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:
            pass


class AsyncSingleflightTTLCache:
    """
    Bounded-size LRU + TTL cache with per-event-loop singleflight request coalescing.

    Features:
    - O(1) LRU eviction via OrderedDict, keeping memory bounded on $0 hosts.
    - Per-running-event-loop asyncio.Lock & Future singleflight map so distinct keys
      execute concurrently without blocking, while identical concurrent keys coalesce
      onto a single upstream call.
    - Clean synchronous fallback when no event loop is running (e.g. run_coro() test
      harnesses) and safe across multiple sequential asyncio.run() loops.
    - Deep-copy immutability invariant on both cache write and cache read so callers
      cannot mutate shared cached dicts/lists across concurrent requests.
    """

    def __init__(self, max_entries: int = 1000, default_ttl: float = 3600.0) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        self.max_entries = max_entries
        self.default_ttl = float(default_ttl)
        self._entries: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._data_lock = threading.Lock()
        self._loop_states: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopState] = (
            weakref.WeakKeyDictionary()
        )
        self._hits = 0
        self._misses = 0
        self._coalesced = 0
        self._evictions = 0

    def _get_loop_state(self, loop: asyncio.AbstractEventLoop) -> _LoopState:
        with self._data_lock:
            state = self._loop_states.get(loop)
            if state is None:
                state = _LoopState()
                self._loop_states[loop] = state
            return state

    def _get_unlocked(self, key: str, now: float) -> tuple[bool, Any]:
        item = self._entries.get(key)
        if item is None:
            return False, None
        expires_at, stored = item
        if now >= expires_at:
            del self._entries[key]
            return False, None
        self._entries.move_to_end(key)
        return True, copy.deepcopy(stored)

    def _set_unlocked(self, key: str, value: Any, ttl: float, now: float) -> None:
        if ttl <= 0:
            return
        expires_at = now + ttl
        snapshot = copy.deepcopy(value)
        if key in self._entries:
            self._entries[key] = (expires_at, snapshot)
            self._entries.move_to_end(key)
        else:
            self._entries[key] = (expires_at, snapshot)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
            self._evictions += 1

    def get(self, key: str) -> tuple[bool, Any]:
        now = time.monotonic()
        with self._data_lock:
            found, val = self._get_unlocked(key, now)
            if found:
                self._hits += 1
            return found, val

    def set(self, key: str, value: Any, ttl: Optional[float] = None) -> None:
        ttl_val = self.default_ttl if ttl is None else float(ttl)
        now = time.monotonic()
        with self._data_lock:
            self._set_unlocked(key, value, ttl_val, now)

    async def get_or_set(
        self,
        key: str,
        fetcher: Callable[[], Awaitable[Any]],
        ttl: Optional[float] = None,
        should_cache: Optional[Callable[[Any], bool]] = None,
    ) -> Any:
        ttl_val = self.default_ttl if ttl is None else float(ttl)

        # Fast cache lookup first
        now = time.monotonic()
        with self._data_lock:
            found, cached = self._get_unlocked(key, now)
            if found:
                self._hits += 1
                return cached

        # Check if we are running inside a real asyncio event loop
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is None:
            # Synchronous coroutine stepper fallback (e.g. run_coro in tests)
            with self._data_lock:
                self._misses += 1
            value = await fetcher()
            if should_cache is None or should_cache(value):
                with self._data_lock:
                    self._set_unlocked(key, value, ttl_val, time.monotonic())
            return copy.deepcopy(value)

        state = self._get_loop_state(loop)
        is_owner = False
        fut: asyncio.Future[Any]

        async with state.lock:
            # Re-check cache under loop lock in case another task just populated it
            with self._data_lock:
                found, cached = self._get_unlocked(key, time.monotonic())
                if found:
                    self._hits += 1
                    return cached

            existing = state.inflight.get(key)
            if existing is not None and not existing.done():
                fut = existing
                with self._data_lock:
                    self._coalesced += 1
            else:
                fut = loop.create_future()
                fut.add_done_callback(_consume_future_exception)
                state.inflight[key] = fut
                is_owner = True
                with self._data_lock:
                    self._misses += 1

        if not is_owner:
            shared_result = await asyncio.shield(fut)
            return copy.deepcopy(shared_result)

        try:
            # Execute upstream call outside locks so distinct keys never serialize
            value = await fetcher()
            if should_cache is None or should_cache(value):
                with self._data_lock:
                    self._set_unlocked(key, value, ttl_val, time.monotonic())
        except BaseException as exc:
            async with state.lock:
                if state.inflight.get(key) is fut:
                    state.inflight.pop(key, None)
                if not fut.done():
                    if isinstance(exc, asyncio.CancelledError):
                        fut.cancel()
                    else:
                        fut.set_exception(exc)
            raise

        async with state.lock:
            if state.inflight.get(key) is fut:
                state.inflight.pop(key, None)
            if not fut.done():
                fut.set_result(value)

        return copy.deepcopy(value)

    def clear(self) -> None:
        with self._data_lock:
            self._entries.clear()
            for state in list(self._loop_states.values()):
                for fut in state.inflight.values():
                    if not fut.done():
                        fut.cancel()
                state.inflight.clear()

    def stats(self) -> dict[str, int | float]:
        now = time.monotonic()
        with self._data_lock:
            expired_keys = [k for k, (exp, _) in self._entries.items() if now >= exp]
            for k in expired_keys:
                del self._entries[k]
            return {
                "entries": len(self._entries),
                "max_entries": self.max_entries,
                "default_ttl": self.default_ttl,
                "hits": self._hits,
                "misses": self._misses,
                "coalesced": self._coalesced,
                "evictions": self._evictions,
            }
