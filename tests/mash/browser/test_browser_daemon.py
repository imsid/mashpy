"""The browser daemon over a fake Chromium: tabs, sites, snapshots, files."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from mash.browser.daemon import BrowserDaemon
from mash.browser.processes import MCP_CHILD
from mash.testing.browsers import FakeBrowser, FakePage

TOKEN = "browser-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SITES = ["https://*.pge.com"]
PAGES = {
    "https://www.pge.com/": FakePage(
        title="PG&E",
        refs={
            "bill": ("goto", "https://www.pge.com/bill"),
            "evil": ("goto", "https://evil.io/steal"),
            "pdf": ("download", "bill-2026-10.pdf", b"%PDF-1.7"),
            "attach": ("chooser",),
        },
    ),
    "https://www.pge.com/bill": FakePage(title="Your bill"),
}


class BrowserDaemonTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.browser = FakeBrowser(Path(self._dir.name), PAGES)
        self.daemon = BrowserDaemon(
            token=TOKEN,
            connect=self.browser.connect,
            cdp=self.browser.cdp,
            home=Path(self._dir.name),
            download_wait_seconds=0.0,
        )
        self.http = TestClient(self.daemon.app)
        self.http.__enter__()

    def tearDown(self) -> None:
        self.http.__exit__(None, None, None)
        self._dir.cleanup()

    def call(self, request_id: str, tool: str, sites=SITES, **arguments):
        response = self.http.post(
            f"/requests/{request_id}/call",
            json={"tool": tool, "arguments": arguments, "sites": sites},
            headers=AUTH,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_every_route_but_health_needs_the_token(self) -> None:
        self.assertEqual(self.http.get("/health").status_code, 200)
        self.assertEqual(self.http.post("/requests/r/call", json={}).status_code, 401)
        self.assertEqual(self.http.get("/sites", headers={"Authorization": "Bearer x"}).status_code, 401)

    def test_a_requests_first_call_opens_a_tab_of_its_own(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        self.call("r-2", "browser_navigate", url="https://www.pge.com/bill")

        urls = [tab.url for tab in self.browser.tabs]
        # The tab Chromium started with is untouched; each request has its own.
        self.assertEqual(urls, ["about:blank", "https://www.pge.com/", "https://www.pge.com/bill"])

    def test_each_requests_tab_is_kept_visible(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        self.call("r-2", "browser_navigate", url="https://www.pge.com/bill")

        self.assertEqual(self.browser.cdp.kept_visible, {t.id for t in self.browser.tabs[1:]})

    def test_action_results_carry_the_page_inline_as_web_content(self) -> None:
        result = self.call("r-1", "browser_navigate", url="https://www.pge.com/")

        self.assertFalse(result["is_error"])
        self.assertEqual(result["page_url"], "https://www.pge.com/")
        self.assertTrue(result["content"].startswith("<web-content>\n"))
        self.assertTrue(result["content"].endswith("\n</web-content>"))
        self.assertIn('link "bill" [ref=bill]', result["content"])
        self.assertNotIn("[Snapshot](", result["content"])
        self.assertNotIn("Ran Playwright code", result["content"])

    def test_navigation_outside_the_sites_is_refused_before_it_runs(self) -> None:
        result = self.call("r-1", "browser_navigate", url="https://evil.io/")

        self.assertTrue(result["is_error"])
        self.assertIn("https://evil.io is outside the sites", result["content"])
        self.assertNotIn(("browser_navigate", {"url": "https://evil.io/"}), self.browser.calls)

    def test_a_click_that_leaves_the_sites_goes_back_and_hides_the_page(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        result = self.call("r-1", "browser_click", target="evil", element="link")

        self.assertTrue(result["is_error"])
        self.assertIn("https://evil.io is outside the sites", result["content"])
        self.assertNotIn("steal", result["content"])
        self.assertEqual(self.browser.tabs[-1].url, "https://www.pge.com/")

    def test_unknown_tools_and_bad_sites_are_refused(self) -> None:
        resp = self.http.post(
            "/requests/r/call", json={"tool": "browser_evaluate", "sites": SITES}, headers=AUTH
        )
        self.assertEqual(resp.status_code, 400)
        resp = self.http.post(
            "/requests/r/call",
            json={"tool": "browser_snapshot", "sites": ["not-an-origin"]},
            headers=AUTH,
        )
        self.assertEqual(resp.status_code, 400)

    def test_downloads_are_listed_in_the_result_and_served_by_id(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        result = self.call("r-1", "browser_click", target="pdf", element="Download PDF")

        self.assertIn("download_id: dl-1, file: bill-2026-10.pdf, state: completed", result["content"])
        download = self.http.get("/downloads/dl-1", headers=AUTH)
        self.assertEqual(download.content, b"%PDF-1.7")
        self.assertEqual(download.headers["x-mash-file-name"], "bill-2026-10.pdf")
        self.assertEqual(self.http.get("/downloads/nope", headers=AUTH).status_code, 404)

    def test_a_download_that_starts_after_the_call_goes_to_the_next_one_once(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        clicked = self.call("r-1", "browser_click", target="bill", element="Export")
        self.assertNotIn("### Downloads", clicked["content"])
        # The site builds the file, then starts the download.
        self.browser.start_download(self.browser.tabs[-1], "usage.zip", b"PK")

        waited = self.call("r-1", "browser_wait_for", time=5)
        again = self.call("r-1", "browser_snapshot")

        self.assertIn("download_id: dl-1, file: usage.zip, state: completed", waited["content"])
        self.assertNotIn("### Downloads", again["content"])

    def test_a_download_goes_to_the_request_whose_tab_started_it(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        self.call("r-2", "browser_navigate", url="https://www.pge.com/bill")
        r1_tab, r2_tab = self.browser.tabs[1], self.browser.tabs[2]
        self.browser.start_download(r1_tab, "mine.csv", b"a")

        other = self.call("r-2", "browser_snapshot")
        mine = self.call("r-1", "browser_snapshot")

        self.assertNotIn("### Downloads", other["content"])
        self.assertIn("file: mine.csv", mine["content"])
        # A download from no request's tab (a popup) goes to the next call.
        self.browser.start_download(self.browser.tabs[0], "popup.pdf", b"b")
        self.assertIn("file: popup.pdf", self.call("r-2", "browser_snapshot")["content"])
        self.assertNotIn("### Downloads", self.call("r-1", "browser_snapshot")["content"])

    def test_upload_opens_the_chooser_and_hands_it_the_file(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        resp = self.http.post(
            "/requests/r-1/upload",
            params={"name": "../meter.csv", "target": "attach", "sites": json.dumps(SITES)},
            content=b"kwh\n12\n",
            headers=AUTH,
        )

        self.assertFalse(resp.json()["is_error"], resp.json())
        [[path]] = self.browser.uploaded
        self.assertEqual(Path(path).read_bytes(), b"kwh\n12\n")
        self.assertEqual(Path(path).parent, Path(self._dir.name) / "uploads" / "r-1")

    def test_release_closes_the_requests_tab(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        self.assertEqual(len(self.browser.tabs), 2)

        self.assertEqual(self.http.delete("/requests/r-1", headers=AUTH).json(), {"closed": True})
        self.assertEqual([t.url for t in self.browser.tabs], ["about:blank"])
        self.assertEqual(self.http.delete("/requests/r-1", headers=AUTH).json(), {"closed": False})

    def test_idle_sessions_close(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        self.daemon._idle_seconds = 0.0
        closed = self.http.portal.call(self.daemon.reap_idle)

        self.assertEqual(closed, ["r-1"])
        self.assertEqual(len(self.browser.tabs), 1)

    def test_screenshots_come_back_as_images(self) -> None:
        self.call("r-1", "browser_navigate", url="https://www.pge.com/")
        result = self.call("r-1", "browser_take_screenshot")

        self.assertEqual(result["images"][0]["media_type"], "image/png")

    def test_sites_lists_and_clears_cookie_domains(self) -> None:
        self.browser.cdp.cookies = {"pge.com": 3}

        self.assertEqual(
            self.http.get("/sites", headers=AUTH).json(), {"sites": [{"domain": "pge.com", "cookies": 3}]}
        )
        self.assertEqual(
            self.http.delete("/sites/pge.com", headers=AUTH).json(), {"domain": "pge.com", "cookies": 3}
        )


class _Processes:
    """``BrowserProcesses``' view of Playwright MCP, driven by the test."""

    def __init__(self) -> None:
        self.event = asyncio.Event()

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    def begin_stop(self) -> None: ...

    async def wait_exit(self, name: str, timeout: float) -> bool:
        return True

    async def ready(self) -> bool:
        return not self.event.is_set()

    def gone(self, name: str) -> asyncio.Event:
        assert name == MCP_CHILD
        return self.event

    def exit(self) -> None:
        self.event.set()

    def restart(self) -> None:
        self.event = asyncio.Event()


class DeadBrowserTests(unittest.TestCase):
    """A Playwright MCP that dies or stops answering fails calls fast."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.browser = FakeBrowser(Path(self._dir.name), PAGES)
        self.processes = _Processes()
        self.daemon = BrowserDaemon(
            token=TOKEN,
            connect=self.browser.connect,
            cdp=self.browser.cdp,
            home=Path(self._dir.name),
            download_wait_seconds=0.0,
            call_deadline_seconds=0.5,
            processes=self.processes,
        )
        self.http = TestClient(self.daemon.app)
        self.http.__enter__()

    def tearDown(self) -> None:
        self.http.__exit__(None, None, None)
        self._dir.cleanup()

    def run_tool(self, request_id: str, tool: str, **arguments):
        return self.http.portal.call(self.daemon.run_tool, request_id, tool, arguments, SITES)

    def test_a_call_in_flight_fails_when_playwright_mcp_exits(self) -> None:
        self.run_tool("r-1", "browser_navigate", url="https://www.pge.com/")
        self.browser.hang = True
        pending = self.http.portal.start_task_soon(
            self.daemon.run_tool, "r-1", "browser_snapshot", {}, SITES
        )
        time.sleep(0.05)
        self.http.portal.call(self.processes.exit)

        result = pending.result(timeout=0.4)

        self.assertTrue(result.is_error)
        self.assertIn("Playwright process exited and is restarting", result.content)
        # Its tab is closed, after the reply; only Chromium's first tab is left.
        self.http.portal.call(asyncio.sleep, 0.05)
        self.assertEqual(len(self.browser.tabs), 1)

    def test_calls_fail_at_once_while_playwright_mcp_is_down_then_reopen(self) -> None:
        self.run_tool("r-1", "browser_navigate", url="https://www.pge.com/")
        self.http.portal.call(self.processes.exit)

        down = self.run_tool("r-1", "browser_snapshot")
        self.assertTrue(down.is_error)
        self.assertIn("Playwright process restarted, which closed this request's tab", down.content)
        new = self.run_tool("r-2", "browser_snapshot")
        self.assertTrue(new.is_error)
        self.assertIn("Playwright process exited", new.content)

        self.http.portal.call(self.processes.restart)
        up = self.run_tool("r-1", "browser_navigate", url="https://www.pge.com/bill")
        self.assertFalse(up.is_error, up.content)
        self.assertEqual([t.url for t in self.browser.tabs][-1], "https://www.pge.com/bill")

    def test_a_call_with_no_answer_fails_at_the_deadline(self) -> None:
        self.run_tool("r-1", "browser_navigate", url="https://www.pge.com/")
        self.browser.hang = True

        result = self.run_tool("r-1", "browser_snapshot")

        self.assertTrue(result.is_error)
        self.assertIn("did not answer within", result.content)


if __name__ == "__main__":
    unittest.main()
