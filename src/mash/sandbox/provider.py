"""Sandbox providers: where each policy's sandbox runs.

``SandboxProvider`` is the interface ``SandboxManager`` starts and stops
sandboxes through. ``ensure(policy_id)`` makes sure the policy's sandbox
exists and is running, and returns how the host reaches its daemon: a
``SandboxEndpoint``. Every call into the sandbox then goes from the manager to
the daemon directly, never through the provider.

This module holds the interface and what every provider shares: the image,
the policy labels, the namespace and the health wait. ``docker.py`` holds
``DockerSandboxProvider``, the provider Mash ships.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from typing import Mapping, Protocol

import httpx

POLICY_LABEL = "mash.sandbox.policy"
NAMESPACE_LABEL = "mash.namespace"
DEFAULT_NAMESPACE = "mash"
MASH_SANDBOX_IMAGE_ENV = "MASH_SANDBOX_IMAGE"
MASH_SANDBOX_NAMESPACE_ENV = "MASH_SANDBOX_NAMESPACE"
SANDBOX_IMAGE_REPOSITORY = "ghcr.io/imsid/mash-sandbox"
_NAMESPACE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")


def default_sandbox_image() -> str:
    """Mash's sandbox image for the installed mashpy version."""
    try:
        tag = version("mashpy")
    except PackageNotFoundError:
        tag = "latest"
    return f"{SANDBOX_IMAGE_REPOSITORY}:{tag}"


@dataclass(frozen=True)
class SandboxEndpoint:
    """How the host reaches one policy's sandbox daemon.

    ``headers`` go on every call to the daemon, for a provider whose URL needs
    an auth header of its own, such as a cloud vendor's. They may not include
    ``Authorization``, which carries ``token``.
    """

    policy_id: str
    base_url: str
    token: str
    headers: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if any(name.lower() == "authorization" for name in self.headers):
            raise ValueError("endpoint headers may not set Authorization; it carries the token")


@dataclass(frozen=True)
class SandboxInfo:
    """One sandbox the provider knows, running or stopped."""

    policy_id: str
    name: str
    running: bool
    status: str
    #: When the running sandbox started, in Unix seconds, if the provider knows.
    started_at: float | None = None


class SandboxUnavailableError(RuntimeError):
    """A policy's sandbox could not be started or reached."""


class SandboxProvider(Protocol):
    """Where each policy's sandbox runs. ``SandboxManager`` is the only caller.

    The rules every provider keeps are in ``AGENTS.md`` in this package.
    """

    async def prepare(self) -> None:
        """Get ready to start sandboxes, once, when the host starts."""
        ...

    async def ensure(self, policy_id: str) -> SandboxEndpoint:
        """The policy's sandbox, running and healthy; created or started if needed.

        Never called twice at once for one policy.
        """
        ...

    async def stop(self, policy_id: str) -> None:
        """Stop the policy's sandbox. Its files stay."""
        ...

    async def delete(self, policy_id: str) -> None:
        """Remove the policy's sandbox and its files."""
        ...

    async def list(self) -> list[SandboxInfo]:
        """Every sandbox of this deployment, running or stopped."""
        ...

    async def close(self) -> None:
        """Release the provider's clients. Sandboxes keep running."""
        ...


def resolve_namespace(
    explicit_value: str | None = None, environ: Mapping[str, str] | None = None
) -> str:
    """The deployment's sandbox namespace, ``mash`` unless one is set.

    Container, volume and network names are global on a Docker daemon, so two
    deployments on one daemon each set their own namespace.
    """
    env = os.environ if environ is None else environ
    value = str(explicit_value or env.get(MASH_SANDBOX_NAMESPACE_ENV) or "").strip()
    if not value:
        return DEFAULT_NAMESPACE
    if not _NAMESPACE.match(value):
        raise ValueError(
            f"sandbox namespace '{value}' must be lowercase letters, digits, '_', '.' "
            "or '-', starting with a letter or digit"
        )
    return value


def sandbox_key(policy_id: str) -> str:
    """A Docker-safe name part for a policy: Docker names allow no '@' or ':'.

    The id is hashed under a ``policy:`` prefix, so no policy gets the name,
    and so the volume, of a sandbox made before sandboxes were per policy.
    """
    return hashlib.sha256(f"policy:{policy_id}".encode()).hexdigest()[:16]


def sandbox_labels(policy_id: str, namespace: str = DEFAULT_NAMESPACE) -> dict[str, str]:
    return {POLICY_LABEL: policy_id, NAMESPACE_LABEL: namespace}


async def wait_healthy(
    base_url: str, *, timeout: float, what: str, headers: Mapping[str, str] | None = None
) -> None:
    """Poll ``{base_url}/health``, sending ``headers``, until it answers 200."""
    deadline = time.monotonic() + timeout
    last_error = "no response"
    async with httpx.AsyncClient(timeout=5.0, headers=dict(headers or {})) as client:
        while True:
            try:
                response = await client.get(f"{base_url}/health")
                if response.status_code == 200:
                    return
                last_error = f"status {response.status_code}"
            except httpx.HTTPError as exc:
                last_error = str(exc) or exc.__class__.__name__
            if time.monotonic() >= deadline:
                raise SandboxUnavailableError(f"{what} is not healthy at {base_url}: {last_error}")
            await asyncio.sleep(0.25)


__all__ = [
    "DEFAULT_NAMESPACE",
    "MASH_SANDBOX_IMAGE_ENV",
    "MASH_SANDBOX_NAMESPACE_ENV",
    "NAMESPACE_LABEL",
    "POLICY_LABEL",
    "SANDBOX_IMAGE_REPOSITORY",
    "SandboxEndpoint",
    "SandboxInfo",
    "SandboxProvider",
    "SandboxUnavailableError",
    "default_sandbox_image",
    "resolve_namespace",
    "sandbox_key",
    "sandbox_labels",
    "wait_healthy",
]
