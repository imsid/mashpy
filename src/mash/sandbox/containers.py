"""The lifecycle the host keeps for per-policy containers: sandboxes and browsers.

``ContainerManager`` starts a policy's container on first use, under a per-policy
lock, stops containers left idle for ``idle_seconds``, and keeps at most
``max_running`` running, stopping the least recently used idle one to make
room. Every call into a container goes through ``_use``, which counts it as in
use for the call's length. ``SandboxManager`` and ``BrowserManager`` add the
calls their containers answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import defaultdict
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol, TypeVar
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

T = TypeVar("T")


class ContainerEndpoint(Protocol):
    policy_id: str
    base_url: str
    token: str


class ContainerProvider(Protocol):
    async def prepare(self) -> None: ...

    async def ensure(self, policy_id: str) -> Any: ...

    async def stop(self, policy_id: str) -> None: ...

    async def delete(self, policy_id: str) -> None: ...

    async def list(self) -> list[Any]: ...

    async def close(self) -> None: ...


class ContainerManager:
    """Reaches policies' containers of one kind through a provider."""

    #: Used in log lines and errors: "sandbox", "browser".
    kind = "container"
    kinds = "containers"
    #: Raised when a container cannot be started or reached.
    unavailable_error: type[Exception] = RuntimeError
    #: Raised when every running container is busy and the cap allows no more.
    capacity_error: type[Exception] = RuntimeError

    def __init__(
        self,
        provider: ContainerProvider,
        *,
        idle_seconds: float,
        max_running: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if idle_seconds <= 0:
            raise ValueError("idle_seconds must be positive")
        if max_running < 1:
            raise ValueError("max_running must be at least 1")
        self.provider = provider
        self.idle_seconds = float(idle_seconds)
        self.max_running = int(max_running)
        self._clock = clock
        self._endpoints: dict[str, Any] = {}
        # Policies whose container runs, or is being started, with their last use.
        self._last_used: dict[str, float] = {}
        self._in_flight: dict[str, int] = defaultdict(int)
        self._policy_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._capacity_lock = asyncio.Lock()
        # Policies whose container a caller is stopping to make room; each stays
        # in _last_used, so counted against the cap, until its stop is done.
        self._evicting: set[str] = set()
        self._eviction_done = asyncio.Event()
        self._reaper: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Prepare the provider, adopt the containers already running and start
        the idle reaper.

        After a host restart every running container counts as active as of now.
        """
        await self.provider.prepare()
        now = self._clock()
        for info in await self.provider.list():
            if info.running:
                self._last_used.setdefault(info.policy_id, now)
        if self._reaper is None:
            self._reaper = asyncio.create_task(self._reap_forever())

    async def close(self) -> None:
        """Stop the reaper and close the provider; containers keep running."""
        if self._reaper is not None:
            self._reaper.cancel()
            try:
                await self._reaper
            except asyncio.CancelledError:
                pass
            self._reaper = None
        await self.provider.close()

    def running(self) -> list[str]:
        return list(self._last_used)

    def activity(self, policy_id: str) -> tuple[int, float | None]:
        """Calls in flight in the policy's container, and seconds since its last use.

        The seconds are None for a container this host is not running.
        """
        last = self._last_used.get(policy_id)
        idle = None if last is None else max(0.0, self._clock() - last)
        return self._in_flight.get(policy_id, 0), idle

    async def endpoint(self, policy_id: str) -> Any:
        """The policy's running container, started if needed."""
        return await self._use(policy_id, _identity)

    async def _use(self, policy_id: str, forward: Callable[[Any], Awaitable[T]]) -> T:
        """Call ``forward`` with the policy's running container, counting it as in use."""
        self._in_flight[policy_id] += 1
        try:
            try:
                return await forward(await self._ensure(policy_id))
            except httpx.ConnectError:
                # The container was stopped or replaced behind the host's back;
                # the call never reached it.
                self._endpoints.pop(policy_id, None)
                return await forward(await self._ensure(policy_id))
        except httpx.HTTPError as exc:
            # Timeouts carry no message; name the error instead.
            reason = str(exc) or type(exc).__name__
            raise self.unavailable_error(f"{self.kind} for '{policy_id}' failed: {reason}") from exc
        finally:
            self._in_flight[policy_id] -= 1
            if policy_id in self._endpoints:
                self._last_used[policy_id] = self._clock()

    @contextlib.asynccontextmanager
    async def hold(self, policy_id: str) -> AsyncIterator[Any]:
        """The policy's running container, counted as in use until the block ends."""
        self._in_flight[policy_id] += 1
        try:
            yield await self._ensure(policy_id)
        finally:
            self._in_flight[policy_id] -= 1
            self.touch(policy_id)

    def touch(self, policy_id: str) -> None:
        """Count the policy's container as used now, e.g. while a person views it."""
        if policy_id in self._last_used:
            self._last_used[policy_id] = self._clock()

    async def stop(self, policy_id: str) -> None:
        async with self._policy_locks[policy_id]:
            await self._stop_locked(policy_id)

    async def stop_if_idle(self, policy_id: str) -> bool:
        """Stop the policy's container unless a call is in flight; whether it stopped."""
        async with self._policy_locks[policy_id]:
            if self._in_flight.get(policy_id, 0):
                return False
            await self._stop_locked(policy_id)
            return True

    async def delete(self, policy_id: str) -> None:
        """Stop the policy's container and remove it with its volume."""
        async with self._policy_locks[policy_id]:
            await self._stop_locked(policy_id)
            await self.provider.delete(policy_id)

    async def reap_idle(self) -> list[str]:
        """Stop every container with nothing in flight and no use for ``idle_seconds``."""
        now = self._clock()
        stopped: list[str] = []
        for policy_id, last in list(self._last_used.items()):
            if self._in_flight[policy_id] == 0 and now - last >= self.idle_seconds:
                async with self._policy_locks[policy_id]:
                    # A call may have started while this waited for the lock.
                    if self._in_flight[policy_id] == 0:
                        await self._stop_locked(policy_id)
                        stopped.append(policy_id)
        return stopped

    async def _ensure(self, policy_id: str) -> Any:
        async with self._policy_locks[policy_id]:
            endpoint = self._endpoints.get(policy_id)
            if endpoint is not None:
                return endpoint
            await self._reserve(policy_id)
            try:
                endpoint = await self.provider.ensure(policy_id)
            except Exception as exc:
                self._last_used.pop(policy_id, None)
                if isinstance(exc, self.unavailable_error):
                    raise
                raise self.unavailable_error(
                    f"{self.kind} for '{policy_id}' did not start: {exc}"
                ) from exc
            self._endpoints[policy_id] = endpoint
            return endpoint

    async def _reserve(self, policy_id: str) -> None:
        """Count the policy's container as running, stopping another if the cap is hit.

        The capacity lock only picks a victim; the stop runs outside it, so
        other policies' cold starts don't wait behind a ``docker stop``. The
        victim stays counted until its stop is done, so the cap holds.
        """
        while True:
            victim: str | None = None
            async with self._capacity_lock:
                if policy_id in self._last_used or len(self._last_used) < self.max_running:
                    self._last_used[policy_id] = self._clock()
                    return
                idle = [
                    policy_id
                    for policy_id in self._last_used
                    if self._in_flight[policy_id] == 0 and policy_id not in self._evicting
                ]
                if idle:
                    victim = min(idle, key=lambda policy_id: self._last_used[policy_id])
                    self._evicting.add(victim)
                elif not self._evicting:
                    raise self.capacity_error(
                        f"all {self.max_running} {self.kinds} are busy; try again shortly"
                    )
                else:
                    done = self._eviction_done
            if victim is None:
                # Every idle container is already being stopped; wait for one.
                await done.wait()
                continue
            try:
                # Stop it under its own lock, so this never runs alongside the
                # reaper's or an explicit stop of the same container, and look
                # again once the lock is ours: a call may have started, or that
                # stop may have freed the slot already.
                async with self._policy_locks[victim]:
                    if victim in self._last_used and self._in_flight[victim] == 0:
                        logger.info("stopping %s for %s to make room", self.kind, victim)
                        await self._stop_locked(victim)
            finally:
                self._evicting.discard(victim)
                self._eviction_done.set()
                self._eviction_done = asyncio.Event()

    async def _stop_locked(self, policy_id: str) -> None:
        await self.provider.stop(policy_id)
        self._endpoints.pop(policy_id, None)
        self._last_used.pop(policy_id, None)

    async def _reap_forever(self) -> None:
        interval = min(60.0, self.idle_seconds / 4)
        while True:
            await asyncio.sleep(interval)
            try:
                await self.reap_idle()
            except Exception:  # pragma: no cover - logged, retried next pass
                logger.exception("stopping idle %s failed", self.kinds)


async def _identity(endpoint: Any) -> Any:
    return endpoint


def bearer(endpoint: ContainerEndpoint) -> dict[str, str]:
    return {"Authorization": f"Bearer {endpoint.token}"}


# Characters a path segment may carry unencoded (RFC 3986 pchar, less the
# unreserved ones `quote` always keeps).
_SEGMENT_SAFE = "!$&'()*+,;=:@"


class UnsafePathError(ValueError):
    """A path part would leave the daemon route it was meant for."""


def daemon_path(*segments: str, tail: str | None = None, query: str = "") -> str:
    """The path, and query, of a call to a container's daemon.

    Each of ``segments`` is one path segment. ``tail`` is a path of any number
    of segments that follows them, such as the path a link forwards to a port;
    an empty ``tail`` ends the path with a slash. Every segment is
    percent-encoded, and ``.`` and ``..`` segments are refused: the HTTP client
    resolves them, so ``/ports/1/../../exec`` would reach the daemon's
    ``/exec`` with the host's token. ``query`` is appended as given.
    """
    parts: list[str] = []
    for segment in segments:
        if segment in ("", ".", "..") or "/" in segment:
            raise UnsafePathError(f"'{segment}' is not a single path segment")
        parts.append(quote(segment, safe=_SEGMENT_SAFE))
    if tail is not None:
        for segment in tail.split("/"):
            if segment in (".", ".."):
                raise UnsafePathError(f"path '{tail}' has a '{segment}' segment")
            parts.append(quote(segment, safe=_SEGMENT_SAFE))
    path = "/" + "/".join(parts)
    return f"{path}?{query}" if query else path


__all__ = [
    "ContainerManager",
    "ContainerProvider",
    "UnsafePathError",
    "bearer",
    "daemon_path",
]
