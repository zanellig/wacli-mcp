"""Keeping wacli's message store current while the server runs, so that a read doesn't have to sync first.

Every agent session runs its own server, but only one process can receive messages into a store. The first
session to find the store free does it. The others watch, and one of them takes over when it ends.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, NoReturn

import anyio

from wacli_mcp.wacli import Wacli
from wacli_mcp.wacli_errors import WacliError

# Connecting and catching up takes about two seconds, unless the store is days behind.
_PATIENCE_SECONDS = 10
# How often to look at another process's sync: once it has caught up, and until then.
_WATCH_SECONDS = 30
_WATCH_CATCH_UP_SECONDS = 2
_RETRY_SECONDS = 30


class StoreSync:
    """Receives messages into wacli's store in the background. When not `enabled` it does nothing."""

    def __init__(self, wacli: Wacli, *, enabled: bool) -> None:
        self._wacli = wacli
        self._enabled = enabled
        # The store has every message WhatsApp held for it.
        self._current = False
        self._error: str | None = None
        # Set unless the store is catching up, which is the only state worth waiting in.
        self._settled = anyio.Event()
        self._behind_since = 0.0

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Keep the store current inside this block."""
        if not self._enabled:
            yield
            return
        async with anyio.create_task_group() as tasks:
            self._behind_since = anyio.current_time()
            tasks.start_soon(self._keep_current)
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()

    @property
    def current(self) -> bool:
        """Whether the store is known to have every message. Never true when not enabled."""
        return self._current

    def warning(self) -> str | None:
        """What a reader of the store should know about its age, if anything."""
        if self._current or not self._enabled:
            return None
        if self._error:
            return f"wacli is not receiving new messages, so recent ones may be missing. Details: {self._error}"
        return (
            "wacli is still receiving the messages that arrived while it was not connected, so recent ones may be "
            "missing. Read again in a minute."
        )

    def status(self) -> dict[str, Any]:
        if not self._enabled:
            return {"enabled": False}
        return {"enabled": True, "current": self._current, "error": self._error}

    async def catch_up(self) -> None:
        """Wait until the store is current, but not when it can't be, nor past the first seconds of a long catch-up."""
        if self._enabled:
            with anyio.CancelScope(deadline=self._behind_since + _PATIENCE_SECONDS):
                await self._settled.wait()

    async def _keep_current(self) -> NoReturn:
        while True:
            try:
                current = await self._wacli.synced_by_another_process()
                if current is None:
                    await self._wacli.follow(self._report)
                self._report(current)
                pause = _WATCH_SECONDS if current else _WATCH_CATCH_UP_SECONDS
            except WacliError as exc:
                if exc.store_locked:
                    # Another process took the store just now, so look at how it is doing.
                    continue
                self._report(False, str(exc))
                pause = _RETRY_SECONDS
            await anyio.sleep(pause)

    def _report(self, current: bool, error: str | None = None) -> None:
        if current or error:
            self._settled.set()
        elif self._settled.is_set():
            self._settled = anyio.Event()
            self._behind_since = anyio.current_time()
        self._current = current
        self._error = error
