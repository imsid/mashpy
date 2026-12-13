"""``CloudSandboxProvider``: the Mash side of a provider an app writes for its vendor.

Mash names no cloud vendor. An app that runs sandboxes on one subclasses
``CloudSandboxProvider`` and writes the vendor calls with its SDK:

- ``find_sandbox(labels)``: the sandbox carrying these labels, or ``None``.
- ``create_sandbox(spec)``: create one from a ``SandboxSpec``.
- ``start_sandbox`` / ``stop_sandbox``: start or stop it; its disk outlives a
  stop.
- ``remove_sandbox``: remove it and its disk.
- ``list_sandboxes(labels)``: every sandbox carrying these labels.
- ``sandbox_url(sandbox, port)``: the URL the host reaches ``port`` at, and
  any headers that URL needs.

and, when its vendor can swap a sandbox's image and keep its disk,
``replace_sandbox``. The base class does the rest, which the vendor has no say
in: the policy's token, the image, the daemon's command and environment, the
disk path, the labels, refusing a URL that is not HTTPS, the health wait, and
building ``SandboxEndpoint`` and ``SandboxInfo``. The app passes it to the host
like any provider::

    host.configure_sandboxes(SandboxManager(MyVendorProvider(client, host_secret=secret)))

The rules a provider keeps are in ``AGENTS.md`` in this package.
"""

from __future__ import annotations

import ipaddress
import logging
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlsplit

from .daemon import MASH_SANDBOX_TOKEN_ENV, SANDBOX_PORT, WORKSPACES_ROOT
from .provider import (
    MASH_SANDBOX_IMAGE_ENV,
    NAMESPACE_LABEL,
    POLICY_LABEL,
    SandboxEndpoint,
    SandboxInfo,
    SandboxUnavailableError,
    default_sandbox_image,
    resolve_namespace,
    sandbox_labels,
    wait_healthy,
)
from .tokens import derive_sandbox_token

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SandboxSpec:
    """What the vendor runs for one policy. The base class builds it."""

    image: str
    #: The daemon's command, run as root.
    command: list[str]
    #: The sandbox's whole environment: the policy's token and nothing else.
    env: dict[str, str]
    #: Where the disk that outlives a stop is mounted.
    disk_path: str
    #: The daemon's port, which ``sandbox_url`` exposes.
    port: int
    #: Set on the sandbox, and passed to ``find_sandbox`` and ``list_sandboxes``.
    labels: dict[str, str]


@dataclass(frozen=True)
class CloudSandbox:
    """One sandbox as the vendor reports it."""

    id: str
    labels: Mapping[str, str]
    image: str
    running: bool
    status: str = ""
    #: When the running sandbox started, in Unix seconds, if the vendor says.
    started_at: float | None = None


class CloudSandboxProvider(ABC):
    """A ``SandboxProvider`` whose vendor calls a subclass writes."""

    def __init__(
        self,
        *,
        host_secret: str,
        image: str | None = None,
        namespace: str | None = None,
        environ: Mapping[str, str] | None = None,
        health_timeout: float = 120.0,
    ) -> None:
        if not str(host_secret or "").strip():
            raise ValueError("a host secret is required to start sandboxes")
        env = os.environ if environ is None else environ
        self._host_secret = host_secret
        self.image = image or env.get(MASH_SANDBOX_IMAGE_ENV) or default_sandbox_image()
        self.namespace = resolve_namespace(namespace, env)
        self._health_timeout = float(health_timeout)

    # The vendor's calls, written by the subclass.

    @abstractmethod
    async def find_sandbox(self, labels: Mapping[str, str]) -> CloudSandbox | None:
        """The sandbox carrying every one of ``labels``, or ``None``."""

    @abstractmethod
    async def create_sandbox(self, spec: SandboxSpec) -> CloudSandbox:
        """Create a sandbox from ``spec``, with its labels; it may be left stopped."""

    @abstractmethod
    async def start_sandbox(self, sandbox: CloudSandbox) -> None:
        """Start ``sandbox``."""

    @abstractmethod
    async def stop_sandbox(self, sandbox: CloudSandbox) -> None:
        """Stop ``sandbox``, keeping its disk."""

    @abstractmethod
    async def remove_sandbox(self, sandbox: CloudSandbox) -> None:
        """Remove ``sandbox`` and its disk."""

    @abstractmethod
    async def list_sandboxes(self, labels: Mapping[str, str]) -> list[CloudSandbox]:
        """Every sandbox carrying every one of ``labels``, running or stopped."""

    @abstractmethod
    async def sandbox_url(
        self, sandbox: CloudSandbox, port: int
    ) -> tuple[str, Mapping[str, str]]:
        """The URL the host reaches ``port`` of ``sandbox`` at, and the headers it needs.

        The URL is HTTPS unless it is on a loopback address. The headers open
        only this sandbox: the daemon passes them on to servers the agent runs.
        """

    async def replace_sandbox(self, sandbox: CloudSandbox, spec: SandboxSpec) -> CloudSandbox:
        """Move ``sandbox`` to ``spec.image`` with its disk, if the vendor can.

        Called when the sandbox runs another image than this host's, as after a
        mashpy upgrade. Without it, the sandbox keeps its image and its files.
        """
        raise NotImplementedError

    async def close_client(self) -> None:
        """Close the vendor's client, if it has one."""

    # SandboxProvider.

    async def prepare(self) -> None:
        return None

    async def ensure(self, policy_id: str) -> SandboxEndpoint:
        spec = self.spec(policy_id)
        sandbox = await self.find_sandbox(spec.labels)
        if sandbox is None:
            sandbox = await self.create_sandbox(spec)
        elif sandbox.image != spec.image:
            sandbox = await self._replace(sandbox, spec)
        if not sandbox.running:
            await self.start_sandbox(sandbox)
        url, headers = await self.sandbox_url(sandbox, spec.port)
        url = url.rstrip("/")
        _require_https(url)
        endpoint = SandboxEndpoint(
            policy_id=policy_id,
            base_url=url,
            token=spec.env[MASH_SANDBOX_TOKEN_ENV],
            headers=dict(headers),
        )
        await wait_healthy(
            url,
            timeout=self._health_timeout,
            what=f"sandbox {sandbox.id}",
            headers=endpoint.headers,
        )
        return endpoint

    async def stop(self, policy_id: str) -> None:
        sandbox = await self.find_sandbox(sandbox_labels(policy_id, self.namespace))
        if sandbox is not None and sandbox.running:
            await self.stop_sandbox(sandbox)

    async def delete(self, policy_id: str) -> None:
        sandbox = await self.find_sandbox(sandbox_labels(policy_id, self.namespace))
        if sandbox is not None:
            await self.remove_sandbox(sandbox)

    async def list(self) -> list[SandboxInfo]:
        found = await self.list_sandboxes({NAMESPACE_LABEL: self.namespace})
        return [
            SandboxInfo(
                policy_id=str(sandbox.labels[POLICY_LABEL]),
                name=sandbox.id,
                running=sandbox.running,
                status=sandbox.status or ("running" if sandbox.running else "stopped"),
                started_at=sandbox.started_at,
            )
            for sandbox in found
            if POLICY_LABEL in sandbox.labels
            and sandbox.labels.get(NAMESPACE_LABEL) == self.namespace
        ]

    async def close(self) -> None:
        await self.close_client()

    def spec(self, policy_id: str) -> SandboxSpec:
        """What the vendor runs for ``policy_id``."""
        return SandboxSpec(
            image=self.image,
            command=[
                "mash", "sandbox", "serve", "--host", "0.0.0.0", "--port", str(SANDBOX_PORT)
            ],
            env={MASH_SANDBOX_TOKEN_ENV: derive_sandbox_token(self._host_secret, policy_id)},
            disk_path=WORKSPACES_ROOT,
            port=SANDBOX_PORT,
            labels=sandbox_labels(policy_id, self.namespace),
        )

    async def _replace(self, sandbox: CloudSandbox, spec: SandboxSpec) -> CloudSandbox:
        try:
            return await self.replace_sandbox(sandbox, spec)
        except NotImplementedError:
            logger.warning(
                "sandbox %s runs %s, not %s; it keeps its image, since %s cannot "
                "replace a sandbox and keep its files",
                sandbox.id,
                sandbox.image,
                spec.image,
                type(self).__name__,
            )
            return sandbox


def _require_https(url: str) -> None:
    """Refuse a URL the token would cross a network on in the clear."""
    parts = urlsplit(url)
    if parts.scheme == "https":
        return
    host = parts.hostname or ""
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if parts.scheme == "http" and loopback:
        return
    raise SandboxUnavailableError(
        f"sandbox URL {url} is not HTTPS; the policy's token would cross the network in the clear"
    )


__all__ = ["CloudSandbox", "CloudSandboxProvider", "SandboxSpec"]
