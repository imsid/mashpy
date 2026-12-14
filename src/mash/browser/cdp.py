"""The daemon's own CDP connection to Chromium: downloads and site data.

Playwright MCP attached over CDP does not manage downloads, so they would land
in Chromium's default folder. ``ChromiumCDP`` points them at the daemon's
downloads folder (``Browser.setDownloadBehavior``), records each one from
``Browser.downloadWillBegin`` and ``Browser.downloadProgress``, and reads and
clears cookies for the management API. It reconnects when Chromium restarts.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import websockets

logger = logging.getLogger(__name__)

_RECONNECT_SECONDS = 1.0
_CALL_TIMEOUT = 30.0


@dataclass
class Download:
    """One file a page downloaded, saved as ``<downloads>/<id>``."""

    id: str
    file_name: str
    url: str
    started_at: float
    state: str = "inProgress"
    # The frame that started it; a tab's main frame has the tab's target id.
    frame_id: str = ""


class ChromiumCDP:
    """A browser-level CDP session to the Chromium at ``cdp_url``."""

    def __init__(self, cdp_url: str, *, downloads_dir: Path) -> None:
        self._cdp_url = cdp_url.rstrip("/")
        self.downloads_dir = downloads_dir
        self.downloads: dict[str, Download] = {}
        self._ws: Any = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._connected = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def browser_ws_url(self) -> str:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{self._cdp_url}/json/version")
            response.raise_for_status()
        return str(response.json()["webSocketDebuggerUrl"])

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """One CDP call on the browser, or on an attached target's ``session_id``."""
        await asyncio.wait_for(self._connected.wait(), timeout=_CALL_TIMEOUT)
        message_id = next(self._ids)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        message: dict[str, Any] = {"id": message_id, "method": method, "params": params or {}}
        if session_id is not None:
            message["sessionId"] = session_id
        try:
            await self._ws.send(json.dumps(message))
            reply = await asyncio.wait_for(future, timeout=_CALL_TIMEOUT)
        finally:
            self._pending.pop(message_id, None)
        if "error" in reply:
            raise RuntimeError(f"{method} failed: {reply['error'].get('message')}")
        return dict(reply.get("result") or {})

    async def keep_visible(self, target_id: str) -> None:
        """Keep the tab ``target_id`` rendering while another tab is in front.

        Playwright MCP attaches with ``noDefaults``, so Playwright leaves focus
        emulation off and a tab that is not in front is hidden: it runs no
        animation frames, and every click in it times out waiting for the
        element to be stable. Focus emulation on a session of this
        connection keeps the tab visible while the session stays attached,
        which is until the tab closes or Chromium restarts.
        """
        attached = await self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        await self.call(
            "Emulation.setFocusEmulationEnabled",
            {"enabled": True},
            session_id=str(attached["sessionId"]),
        )

    async def page_targets(self) -> set[str]:
        """The target ids of Chromium's open tabs."""
        targets = (await self.call("Target.getTargets")).get("targetInfos") or []
        return {str(t.get("targetId")) for t in targets if t.get("type") == "page"}

    def download_path(self, download_id: str) -> Path | None:
        download = self.downloads.get(download_id)
        if download is None or download.state != "completed":
            return None
        return self.downloads_dir / download.id

    async def cookie_domains(self) -> list[dict[str, Any]]:
        """``[{domain, cookies}]``: the sites the profile holds cookies for."""
        counts: dict[str, int] = {}
        for cookie in (await self.call("Storage.getCookies")).get("cookies") or []:
            domain = str(cookie.get("domain") or "").lstrip(".")
            if domain:
                counts[domain] = counts.get(domain, 0) + 1
        return [{"domain": domain, "cookies": n} for domain, n in sorted(counts.items())]

    async def clear_domain(self, domain: str) -> int:
        """Delete the cookies of ``domain`` and its subdomains, and its storage."""
        domain = domain.strip().lstrip(".").lower()
        cookies = (await self.call("Storage.getCookies")).get("cookies") or []
        doomed = [
            c
            for c in cookies
            if (d := str(c.get("domain") or "").lstrip(".").lower()) == domain
            or d.endswith(f".{domain}")
        ]
        if doomed:
            # An expired cookie replaces and deletes the stored one.
            await self.call(
                "Storage.setCookies",
                {
                    "cookies": [
                        {
                            "name": c["name"],
                            "value": "",
                            "domain": c["domain"],
                            "path": c.get("path") or "/",
                            "secure": bool(c.get("secure")),
                            "expires": 1,
                        }
                        for c in doomed
                    ]
                },
            )
        # Chromium refuses Storage.clearDataForOrigin on the browser session;
        # it works through any page's session.
        targets = (await self.call("Target.getTargets")).get("targetInfos") or []
        page = next((t for t in targets if t.get("type") == "page"), None)
        created = None
        if page is None:
            created = (await self.call("Target.createTarget", {"url": "about:blank"}))["targetId"]
        target_id = created or page["targetId"]
        attached = await self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session_id = attached["sessionId"]
        try:
            for scheme in ("https", "http"):
                await self.call(
                    "Storage.clearDataForOrigin",
                    {"origin": f"{scheme}://{domain}", "storageTypes": "all"},
                    session_id=session_id,
                )
        finally:
            await self.call("Target.detachFromTarget", {"sessionId": session_id})
            if created is not None:
                await self.call("Target.closeTarget", {"targetId": created})
        return len(doomed)

    async def _run(self) -> None:
        while True:
            try:
                url = await self.browser_ws_url()
                async with websockets.connect(url, max_size=None) as ws:
                    self._ws = ws
                    reader = asyncio.create_task(self._read(ws))
                    await self._send_raw(
                        ws,
                        "Browser.setDownloadBehavior",
                        {
                            "behavior": "allowAndName",
                            "downloadPath": str(self.downloads_dir),
                            "eventsEnabled": True,
                        },
                    )
                    self._connected.set()
                    await reader
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # Chromium is starting or restarting.
                logger.debug("CDP connection to %s: %s", self._cdp_url, exc)
            finally:
                self._connected.clear()
                self._ws = None
                for future in self._pending.values():
                    if not future.done():
                        future.set_result({"error": {"message": "CDP connection closed"}})
            await asyncio.sleep(_RECONNECT_SECONDS)

    async def _send_raw(self, ws: Any, method: str, params: dict[str, Any]) -> None:
        message_id = next(self._ids)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        await ws.send(json.dumps({"id": message_id, "method": method, "params": params}))
        reply = await asyncio.wait_for(future, timeout=_CALL_TIMEOUT)
        if "error" in reply:
            raise RuntimeError(f"{method} failed: {reply['error'].get('message')}")

    async def _read(self, ws: Any) -> None:
        async for raw in ws:
            message = json.loads(raw)
            if "id" in message:
                future = self._pending.get(message["id"])
                if future is not None and not future.done():
                    future.set_result(message)
                continue
            self._on_event(str(message.get("method") or ""), message.get("params") or {})

    def _on_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Browser.downloadWillBegin":
            guid = str(params.get("guid") or "")
            if guid:
                self.downloads[guid] = Download(
                    id=guid,
                    file_name=str(params.get("suggestedFilename") or guid),
                    url=str(params.get("url") or ""),
                    started_at=time.monotonic(),
                    frame_id=str(params.get("frameId") or ""),
                )
        elif method == "Browser.downloadProgress":
            download = self.downloads.get(str(params.get("guid") or ""))
            if download is not None:
                download.state = str(params.get("state") or download.state)


__all__ = ["ChromiumCDP", "Download"]
