"""Browser tokens, site matching, the tool catalog, and result shaping."""

from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mash.browser.catalog import PLAYWRIGHT_MCP_VERSION, RELAYED_TOOLS, load_catalog
from mash.browser.daemon import shape_result
from mash.browser import processes
from mash.browser.processes import BrowserLayout, BrowserProcesses, child_commands
from mash.browser.sites import check_sites, intersect_sites, origin_of, request_sites, url_allowed
from mash.browser.tokens import derive_browser_token, make_view_token, read_view_token

REPO = Path(__file__).resolve().parents[3]


class TokenTests(unittest.TestCase):
    def test_browser_tokens_differ_by_user_and_from_sandbox_tokens(self) -> None:
        from mash.sandbox.tokens import derive_sandbox_token

        self.assertNotEqual(derive_browser_token("s", "p-1"), derive_browser_token("s", "p-2"))
        self.assertNotEqual(derive_browser_token("s", "p-1"), derive_sandbox_token("s", "p-1"))

    def test_view_token_reads_back_until_it_expires(self) -> None:
        token = make_view_token("s", "u@1", "req-1", 2000)

        self.assertEqual(read_view_token("s", token, now=1999), ("u@1", "req-1", 2000))
        self.assertIsNone(read_view_token("s", token, now=2000))

    def test_view_token_from_another_secret_or_tampered_is_refused(self) -> None:
        token = make_view_token("s", "p-1", "req-1", 2000)
        claims, signature = token.split(".")

        self.assertIsNone(read_view_token("other", token, now=0))
        self.assertIsNone(read_view_token("s", f"{claims}x.{signature}", now=0))
        self.assertIsNone(read_view_token("s", "garbage", now=0))


class SiteTests(unittest.TestCase):
    def test_exact_origin(self) -> None:
        sites = ["https://example.com"]
        self.assertTrue(url_allowed("https://example.com/a?b=1", sites))
        self.assertFalse(url_allowed("http://example.com/", sites))
        self.assertFalse(url_allowed("https://www.example.com/", sites))
        self.assertFalse(url_allowed("https://example.com:8443/", sites))

    def test_wildcard_covers_the_domain_and_subdomains_only(self) -> None:
        sites = ["https://*.pge.com"]
        self.assertTrue(url_allowed("https://pge.com/", sites))
        self.assertTrue(url_allowed("https://m.www.pge.com/x", sites))
        self.assertFalse(url_allowed("https://notpge.com/", sites))
        self.assertFalse(url_allowed("https://pge.com.evil.io/", sites))

    def test_the_intersection_keeps_the_narrower_of_each_overlap(self) -> None:
        self.assertEqual(intersect_sites(["https://*.pge.com"], ["https://m.pge.com"]), ["https://m.pge.com"])
        self.assertEqual(intersect_sites(["https://pge.com"], ["https://*.pge.com"]), ["https://pge.com"])
        self.assertEqual(intersect_sites(["*"], ["https://a.com"]), ["https://a.com"])
        self.assertEqual(intersect_sites(["https://a.com"], ["*"]), ["https://a.com"])
        self.assertEqual(
            intersect_sites(["https://*.pge.com", "https://pge.com"], ["https://*.pge.com"]),
            ["https://*.pge.com"],
        )
        # Scheme, port and host must all overlap.
        self.assertEqual(intersect_sites(["http://a.com"], ["https://a.com"]), [])
        self.assertEqual(intersect_sites(["https://a.com:8443"], ["https://a.com"]), [])
        self.assertEqual(intersect_sites(["https://*.pge.com"], ["https://notpge.com"]), [])
        self.assertEqual(intersect_sites(["https://a.com"], []), [])

    def test_a_policy_narrows_a_request_and_never_widens_it(self) -> None:
        agent = ["https://*.pge.com"]
        self.assertEqual(request_sites(agent, None), agent)
        self.assertEqual(request_sites(agent, {"browser_sites": None}), agent)
        self.assertEqual(request_sites(agent, {"browser_sites": []}), [])
        self.assertEqual(request_sites(agent, {"browser_sites": ["*"]}), agent)
        self.assertEqual(request_sites(agent, {"browser_sites": ["https://evil.io"]}), [])

    def test_star_allows_everything_and_blank_is_always_allowed(self) -> None:
        self.assertTrue(url_allowed("https://anything.io/", ["*"]))
        self.assertTrue(url_allowed("about:blank", ["https://example.com"]))
        self.assertFalse(url_allowed("file:///etc/passwd", ["https://example.com"]))
        self.assertFalse(url_allowed("chrome://settings", ["https://example.com"]))

    def test_entries_must_be_origins(self) -> None:
        self.assertEqual(check_sites(["https://a.com", "*"]), ["https://a.com", "*"])
        for bad in ["a.com", "ftp://a.com", "https://a.com/path", "https://a.*.com", "", 5]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                check_sites([bad])

    def test_origin_of(self) -> None:
        self.assertEqual(origin_of("https://a.com:8443/x?y"), "https://a.com:8443")


class CatalogTests(unittest.TestCase):
    def test_catalog_is_the_pinned_version_and_holds_every_relayed_tool(self) -> None:
        catalog = load_catalog()
        self.assertEqual(catalog["version"], PLAYWRIGHT_MCP_VERSION)
        self.assertEqual([t["name"] for t in catalog["tools"]], list(RELAYED_TOOLS))
        for tool in catalog["tools"]:
            self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_the_image_pins_the_same_version(self) -> None:
        dockerfile = (REPO / "Dockerfile.browser").read_text()
        pinned = re.search(r"ARG PLAYWRIGHT_MCP_VERSION=(\S+)", dockerfile)
        self.assertEqual(pinned.group(1), PLAYWRIGHT_MCP_VERSION)

    def test_page_javascript_and_raw_uploads_are_not_relayed(self) -> None:
        for name in ("browser_evaluate", "browser_run_code_unsafe", "browser_file_upload"):
            self.assertNotIn(name, RELAYED_TOOLS)


class ShapeResultTests(unittest.TestCase):
    def test_snapshot_files_are_inlined_and_generated_code_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "output").mkdir()
            (Path(home) / "output" / "page-1.yml").write_text('- button "Pay" [ref=e4]\n')
            raw = {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "### Ran Playwright code\n```js\nawait page.goto('x');\n```\n"
                            "### Page\n- Page URL: https://a.com/bill\n- Page Title: Bill\n"
                            "### Snapshot\n- [Snapshot](output/page-1.yml)\n"
                        ),
                    },
                    {"type": "image", "data": "AAAA", "mimeType": "image/jpeg"},
                ],
                "isError": False,
            }

            result = shape_result(raw, output_root=Path(home))

        self.assertNotIn("Ran Playwright code", result.content)
        self.assertIn('```yaml\n- button "Pay" [ref=e4]\n```', result.content)
        self.assertEqual(result.page_url, "https://a.com/bill")
        self.assertEqual(result.images, [{"media_type": "image/jpeg", "data": "AAAA"}])

    def test_snapshot_links_outside_the_output_folder_are_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            raw = {"content": [{"type": "text", "text": "- [Snapshot](../../etc/x.yml)"}]}
            result = shape_result(raw, output_root=Path(home))
        self.assertEqual(result.content, "- [Snapshot](../../etc/x.yml)")


class ProcessTests(unittest.TestCase):
    def test_children_listen_on_loopback_and_mcp_attaches_to_chromium(self) -> None:
        commands = child_commands(BrowserLayout(home=Path("/home/browser")), chromium="/c")

        self.assertEqual(list(commands), ["xvfb", "chromium", "x11vnc", "playwright-mcp"])
        self.assertIn("--user-data-dir=/home/browser/profile", commands["chromium"])
        self.assertIn("--remote-debugging-address=127.0.0.1", commands["chromium"])
        self.assertIn("-localhost", commands["x11vnc"])
        mcp = commands["playwright-mcp"]
        self.assertEqual(mcp[mcp.index("--cdp-endpoint") + 1], "http://127.0.0.1:9222")
        self.assertNotIn("--host", mcp)



class ProcessesTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_child_that_fails_to_start_is_retried_and_its_exit_is_signalled(self) -> None:
        children = BrowserProcesses(BrowserLayout(Path(tempfile.mkdtemp())))
        self.assertTrue(children.gone("sleeper").is_set())
        spawn = asyncio.create_subprocess_exec
        attempts = 0

        async def flaky_spawn(*argv, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError(12, "Cannot allocate memory")
            return await spawn(*argv, **kwargs)

        with mock.patch.object(processes, "_RESTART_DELAY", 0.0), mock.patch.object(
            processes.asyncio, "create_subprocess_exec", flaky_spawn
        ):
            task = asyncio.create_task(children._keep_running("sleeper", ["sleep", "0.2"], {}))
            while "sleeper" not in children._running:
                await asyncio.sleep(0.01)
            gone = children.gone("sleeper")
            self.assertFalse(gone.is_set())
            children.begin_stop()
            await asyncio.wait_for(gone.wait(), timeout=2.0)
            await task

        self.assertEqual(attempts, 2)

if __name__ == "__main__":
    unittest.main()
