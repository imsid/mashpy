"""CloudSandboxProvider against a fake vendor whose sandboxes are local daemons."""

from __future__ import annotations

import unittest
from typing import Mapping
from unittest.mock import patch

from mash.sandbox.cloud import CloudSandbox, CloudSandboxProvider, SandboxSpec
from mash.sandbox.manager import SandboxManager
from mash.sandbox.provider import SandboxUnavailableError
from mash.sandbox.tokens import derive_sandbox_token
from mash.testing.sandboxes import LocalSandboxProvider

SECRET = "s" * 32


class FakeVendor:
    """A vendor's sandboxes: records with labels, each run by a local daemon."""

    def __init__(self) -> None:
        self.local = LocalSandboxProvider(host_secret=SECRET)
        self.boxes: dict[str, dict] = {}
        self.calls: list[str] = []

    def sandbox(self, box_id: str) -> CloudSandbox:
        box = self.boxes[box_id]
        return CloudSandbox(
            id=box_id, labels=dict(box["labels"]), image=box["image"], running=box["running"]
        )

    def matching(self, labels: Mapping[str, str]) -> list[CloudSandbox]:
        return [
            self.sandbox(box_id)
            for box_id, box in self.boxes.items()
            if all(box["labels"].get(k) == v for k, v in labels.items())
        ]


class VendorProvider(CloudSandboxProvider):
    def __init__(self, vendor: FakeVendor, *, image: str = "mash-sandbox:a", url: str | None = None):
        super().__init__(host_secret=SECRET, image=image, namespace="test", environ={})
        self.vendor = vendor
        self.url = url

    async def find_sandbox(self, labels):
        found = self.vendor.matching(labels)
        return found[0] if found else None

    async def create_sandbox(self, spec: SandboxSpec) -> CloudSandbox:
        box_id = f"sb-{len(self.vendor.boxes) + 1}"
        self.vendor.calls.append(f"create {box_id}")
        self.vendor.boxes[box_id] = {
            "spec": spec, "labels": dict(spec.labels), "image": spec.image, "running": False
        }
        return self.vendor.sandbox(box_id)

    async def start_sandbox(self, sandbox: CloudSandbox) -> None:
        self.vendor.calls.append(f"start {sandbox.id}")
        await self.vendor.local.ensure(sandbox.labels["mash.sandbox.policy"])
        self.vendor.boxes[sandbox.id]["running"] = True

    async def stop_sandbox(self, sandbox: CloudSandbox) -> None:
        self.vendor.calls.append(f"stop {sandbox.id}")
        await self.vendor.local.stop(sandbox.labels["mash.sandbox.policy"])
        self.vendor.boxes[sandbox.id]["running"] = False

    async def remove_sandbox(self, sandbox: CloudSandbox) -> None:
        self.vendor.calls.append(f"remove {sandbox.id}")
        await self.vendor.local.delete(sandbox.labels["mash.sandbox.policy"])
        del self.vendor.boxes[sandbox.id]

    async def list_sandboxes(self, labels):
        return self.vendor.matching(labels)

    async def sandbox_url(self, sandbox: CloudSandbox, port: int):
        if self.url is not None:
            return self.url, {"X-Vendor-Token": f"tok-{sandbox.id}"}
        endpoint = await self.vendor.local.ensure(sandbox.labels["mash.sandbox.policy"])
        return endpoint.base_url + "/", {"X-Vendor-Token": f"tok-{sandbox.id}"}


class ReplacingProvider(VendorProvider):
    async def replace_sandbox(self, sandbox: CloudSandbox, spec: SandboxSpec) -> CloudSandbox:
        self.vendor.calls.append(f"replace {sandbox.id}")
        self.vendor.boxes[sandbox.id]["image"] = spec.image
        return self.vendor.sandbox(sandbox.id)


class CloudSandboxProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.vendor = FakeVendor()

    async def asyncTearDown(self) -> None:
        await self.vendor.local.close()

    async def test_runs_code_in_a_sandbox_created_once_from_the_spec(self) -> None:
        provider = VendorProvider(self.vendor)
        manager = SandboxManager(provider, idle_seconds=900, max_running=2)
        await manager.start()
        try:
            await manager.exec("p-1", agent_id="research", command="echo kept > a.txt", timeout=10)
            endpoint = await manager.endpoint("p-1")
            await manager.stop("p-1")
            result = await manager.exec("p-1", agent_id="research", command="cat a.txt", timeout=10)
        finally:
            await manager.close()

        self.assertEqual(result["output"], "kept")
        self.assertEqual(
            self.vendor.calls, ["create sb-1", "start sb-1", "stop sb-1", "start sb-1"]
        )
        spec = self.vendor.boxes["sb-1"]["spec"]
        self.assertEqual(spec.image, "mash-sandbox:a")
        self.assertEqual(
            spec.command, ["mash", "sandbox", "serve", "--host", "0.0.0.0", "--port", "9000"]
        )
        self.assertEqual(spec.env, {"MASH_SANDBOX_TOKEN": derive_sandbox_token(SECRET, "p-1")})
        self.assertEqual(spec.disk_path, "/home/agent/workspaces")
        self.assertEqual(spec.port, 9000)
        self.assertEqual(
            spec.labels, {"mash.sandbox.policy": "p-1", "mash.namespace": "test"}
        )
        self.assertEqual(endpoint.token, derive_sandbox_token(SECRET, "p-1"))
        self.assertEqual(dict(endpoint.headers), {"X-Vendor-Token": "tok-sb-1"})
        self.assertFalse(endpoint.base_url.endswith("/"))

    async def test_refuses_a_plain_http_url_off_the_machine(self) -> None:
        provider = VendorProvider(self.vendor, url="http://sandbox.example.com")
        with patch("mash.sandbox.cloud.wait_healthy") as healthy:
            with self.assertRaisesRegex(SandboxUnavailableError, "not HTTPS"):
                await provider.ensure("p-1")
        healthy.assert_not_awaited()

    async def test_waits_on_health_with_the_vendor_headers(self) -> None:
        provider = VendorProvider(self.vendor, url="https://sb.example.com/")
        with patch("mash.sandbox.cloud.wait_healthy") as healthy:
            endpoint = await provider.ensure("p-1")
        self.assertEqual(endpoint.base_url, "https://sb.example.com")
        healthy.assert_awaited_once()
        self.assertEqual(healthy.await_args.args, ("https://sb.example.com",))
        self.assertEqual(healthy.await_args.kwargs["headers"], {"X-Vendor-Token": "tok-sb-1"})

    async def test_lists_this_namespace_and_deletes_with_files(self) -> None:
        provider = VendorProvider(self.vendor)
        await provider.ensure("p-1")
        await provider.ensure("p-2")
        await provider.stop("p-2")
        self.vendor.boxes["other"] = {
            "labels": {"mash.sandbox.policy": "p-9", "mash.namespace": "elsewhere"},
            "image": "x",
            "running": True,
        }

        listed = {(info.policy_id, info.running) for info in await provider.list()}
        self.assertEqual(listed, {("p-1", True), ("p-2", False)})

        await provider.delete("p-1")
        self.assertNotIn("sb-1", self.vendor.boxes)
        self.assertIn("p-1", self.vendor.local.deleted)

    async def test_keeps_an_older_image_unless_the_vendor_can_replace_it(self) -> None:
        await VendorProvider(self.vendor, image="mash-sandbox:a").ensure("p-1")

        with self.assertLogs("mash.sandbox.cloud", "WARNING"):
            await VendorProvider(self.vendor, image="mash-sandbox:b").ensure("p-1")
        self.assertEqual(self.vendor.boxes["sb-1"]["image"], "mash-sandbox:a")

        await ReplacingProvider(self.vendor, image="mash-sandbox:b").ensure("p-1")
        self.assertEqual(self.vendor.boxes["sb-1"]["image"], "mash-sandbox:b")
        self.assertEqual(
            [c for c in self.vendor.calls if not c.startswith("start")],
            ["create sb-1", "replace sb-1"],
        )


if __name__ == "__main__":
    unittest.main()
