"""A minimal thread-safe TTL cache, shared by the services that need one."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


class TTLCache:
    """Minimal thread-safe TTL cache. Small enough not to warrant a dependency."""

    def __init__(self, ttl_seconds: float) -> None:
        self._ttl = ttl_seconds
        self._entries: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if time.monotonic() > expires_at:
                del self._entries[key]
                return None
            return value

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._entries[key] = (time.monotonic() + self._ttl, value)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


class PersistentTTLCache(TTLCache):
    """A TTLCache that survives the process, for entries that cost quota.

    The in-memory cache above is the right default: it costs nothing and a
    restart only wastes a request. This one exists for MarketAux, where the
    free tier allows 100 requests a day across every ticker — so a redeploy
    emptying the cache is not a wasted request, it is a share of the daily
    budget spent again on an answer we already had.

    Two things differ from the parent, and both are forced by crossing a
    process boundary:

    * **Expiry is wall-clock, not monotonic.** ``time.monotonic()`` counts from
      an arbitrary zero chosen per process, so a monotonic deadline written by
      one process is meaningless to the next — every entry would read as
      either permanently fresh or already stale depending on which way the
      zeroes fell. ``time.time()`` is comparable across processes, at the price
      of trusting the clock. For a cache measured in hours that trade is fine.
    * **Nothing here may raise.** A cache is an optimisation; a full disk, a
      read-only mount or a half-written file must cost a request, never a
      request handler. Every disk path below degrades to memory-only.

    Set no ``path`` and this behaves exactly like its parent, which is what
    happens when the deployment has no volume attached.
    """

    # A corrupt or absent file is indistinguishable from a cold start, and both
    # are handled the same way: begin empty. Entries are pruned on load, so the
    # file cannot grow without bound across deploys.

    def __init__(self, ttl_seconds: float, path: Optional[str] = None) -> None:
        super().__init__(ttl_seconds)
        self._path = Path(path) if path else None
        self._loaded = False

    def get(self, key: str) -> Optional[Any]:
        self._load_once()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if self._now() > expires_at:
                del self._entries[key]
                return None
            return value

    def set(self, key: str, value: Any) -> None:
        self._load_once()
        with self._lock:
            self._entries[key] = (self._now() + self._ttl, value)
            snapshot = dict(self._entries)
        self._flush(snapshot)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._loaded = True
        self._flush({})

    def _now(self) -> float:
        return time.time()

    def _load_once(self) -> None:
        """Read the file on first use, not at construction.

        Importing a module must not touch the filesystem — it makes import
        order a question about disk state, and it runs in every test that
        imports the module whether or not the test cares about caching.
        """
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            if self._path is None or not self._path.exists():
                return
            try:
                stored = json.loads(self._path.read_text())
            except (OSError, ValueError) as exc:
                logger.warning("Ignoring unreadable cache at %s: %s", self._path, exc)
                return
            if not isinstance(stored, dict):
                logger.warning("Ignoring cache of unexpected shape at %s", self._path)
                return
            now = self._now()
            kept = 0
            for key, entry in stored.items():
                if not isinstance(entry, list) or len(entry) != 2:
                    continue
                expires_at, value = entry
                if not isinstance(expires_at, (int, float)) or now > expires_at:
                    continue
                self._entries[str(key)] = (float(expires_at), value)
                kept += 1
            logger.info(
                "Restored %d of %d cached entries from %s", kept, len(stored), self._path
            )

    def _flush(self, entries: dict[str, tuple[float, Any]]) -> None:
        """Write the whole cache, atomically, dropping what has expired.

        Whole-file rather than append-only: the cache is tens of entries, and a
        rewrite is what keeps expired keys from accumulating. The temporary
        file is a sibling so ``os.replace`` stays within one filesystem, where
        it is atomic — a reader either sees the old file or the new one.
        """
        if self._path is None:
            return
        now = self._now()
        serialisable: dict[str, tuple[float, Any]] = {}
        for key, (expires_at, value) in entries.items():
            if now > expires_at:
                continue
            serialisable[key] = (expires_at, value)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(serialisable)
        except (OSError, TypeError, ValueError) as exc:
            # A value that will not serialise stays in memory and is simply not
            # persisted. Dropping it from the live cache to match the file
            # would make a disk problem into a performance problem.
            logger.warning("Not persisting cache to %s: %s", self._path, exc)
            return
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        try:
            tmp.write_text(payload)
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.warning("Could not write cache to %s: %s", self._path, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
