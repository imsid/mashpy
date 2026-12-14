"""Worklist tools: the script runs for real in a folder, through a stand-in relay."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

import httpx

from mash.logging.trace_context import set_request_id, set_session_id
from mash.sandbox.daemon import run_command
from mash.tools.worklist import (
    build_worklist_tools,
)


class _Harness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        set_request_id("req-1")
        set_session_id("sess-1")
        folder = self.folder

        async def relay(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/files"):
                self.assertEqual(request.url.params["request_id"], "req-1")
                path = os.path.join(folder, request.url.params["path"])
                if not os.path.isfile(path):
                    return httpx.Response(
                        404, json={"error": {"code": "FILE_NOT_FOUND", "message": "missing"}}
                    )
                with open(path, "rb") as fh:
                    return httpx.Response(200, content=fh.read())
            body = json.loads(request.content)
            self.assertEqual(body["request_id"], "req-1")
            result = await run_command(
                body["command"], folder=folder, timeout=body["timeout"], stdin=body["stdin"]
            )
            return httpx.Response(
                200,
                json={
                    "output": result.output,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                },
            )

        client = httpx.AsyncClient
        for module in ("worklist", "sandbox"):
            patcher = patch(
                f"mash.tools.{module}.httpx.AsyncClient",
                lambda **kwargs: client(transport=httpx.MockTransport(relay), **kwargs),
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tools = self._tools()

    def _tools(self, retention_days: int = 30) -> dict[str, Any]:
        tools = build_worklist_tools(
            host_api_url="http://host",
            token="tok",
            agent_id="review",
            app_id="fudge",
            policy_id="pol-1",
            retention_days=retention_days,
        )
        return {tool.name: tool for tool in tools}

    async def _call(self, tool: str, **args: Any) -> Any:
        result = await self.tools[tool].execute(args)
        self.assertFalse(result.is_error, result.content)
        return json.loads(result.content)

    async def _error(self, tool: str, **args: Any) -> str:
        result = await self.tools[tool].execute(args)
        self.assertTrue(result.is_error, result.content)
        return result.content

    def _path(self, *parts: str) -> str:
        return os.path.join(self.folder, "worklists", *parts)

    def _log(self, name: str) -> list[dict[str, Any]]:
        with open(self._path(name, "log.jsonl"), encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]


class WorklistTests(_Harness):

    async def test_create_writes_the_manifest_from_the_request(self) -> None:
        answer = await self._call("worklist_create", name="nov-review", goal="Review November")

        with open(self._path("nov-review", "manifest.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertEqual(answer["manifest"], manifest)
        self.assertEqual(
            {k: v for k, v in manifest.items() if not k.endswith("_ts")},
            {
                "name": "nov-review",
                "goal": "Review November",
                "agent_id": "review",
                "app_id": "fudge",
                "policy_id": "pol-1",
                "session_id": "sess-1",
                "request_id": "req-1",
            },
        )
        self.assertEqual(manifest["created_ts"], manifest["updated_ts"])
        self.assertEqual(self._log("nov-review"), [])

    async def test_a_taken_name_fails(self) -> None:
        await self._call("worklist_create", name="job", goal="one")

        error = await self._error("worklist_create", name="job", goal="two")

        self.assertIn("already exists", error)

    async def test_names_outside_the_charset_are_refused(self) -> None:
        for name in ("../escape", "a/b", "", ".hidden"):
            error = await self._error("worklist_create", name=name, goal="g")
            self.assertIn("name must be", error)
        self.assertFalse(os.path.exists(os.path.join(self.folder, "escape")))

    async def test_put_appends_and_null_removes(self) -> None:
        await self._call("worklist_create", name="job", goal="g")
        await self._call(
            "worklist_put",
            name="job",
            entries=[{"key": "todo:1", "value": {"step": "a"}}, {"key": "todo:2", "value": "b"}],
        )
        answer = await self._call(
            "worklist_put",
            name="job",
            entries=[{"key": "todo:1", "value": None}, {"key": "todo:2", "value": "c"}],
        )

        self.assertEqual(answer["live_keys"], 1)
        self.assertEqual(
            [(line["key"], line["value"]) for line in self._log("job")],
            [("todo:1", {"step": "a"}), ("todo:2", "b"), ("todo:1", None), ("todo:2", "c")],
        )
        got = await self._call("worklist_get", name="job")
        self.assertEqual(list(got["entries"]), ["todo:2"])
        self.assertEqual(got["entries"]["todo:2"]["value"], "c")
        self.assertIn("updated_ts", got["entries"]["todo:2"])

    async def test_get_reads_keys_or_a_prefix(self) -> None:
        await self._call("worklist_create", name="job", goal="g")
        await self._call(
            "worklist_put",
            name="job",
            entries=[
                {"key": "row:b", "value": 2},
                {"key": "row:a", "value": 1},
                {"key": "rules", "value": "r"},
            ],
        )

        by_prefix = await self._call("worklist_get", name="job", prefix="row:")
        by_keys = await self._call("worklist_get", name="job", keys=["rules", "missing"])

        self.assertEqual(list(by_prefix["entries"]), ["row:a", "row:b"])
        self.assertEqual(list(by_keys["entries"]), ["rules"])

    async def test_get_pages_by_limit_and_offset(self) -> None:
        await self._call("worklist_create", name="job", goal="g")
        await self._call(
            "worklist_put",
            name="job",
            entries=[{"key": f"row:{n:03d}", "value": n} for n in range(150)],
        )

        first = await self._call("worklist_get", name="job")
        middle = await self._call("worklist_get", name="job", offset=140, limit=5)
        last = await self._call("worklist_get", name="job", offset=145, limit=5)

        self.assertEqual((len(first["entries"]), first["total"], first["next_offset"]), (100, 150, 100))
        self.assertEqual(list(middle["entries"]), [f"row:{n}" for n in range(140, 145)])
        self.assertEqual(middle["next_offset"], 145)
        self.assertNotIn("next_offset", last)

    async def test_keys_only_lists_keys_without_values(self) -> None:
        await self._call("worklist_create", name="job", goal="g")
        await self._call(
            "worklist_put",
            name="job",
            entries=[{"key": "row:b", "value": 2}, {"key": "row:a", "value": 1}],
        )

        got = await self._call("worklist_get", name="job", keys_only=True)

        self.assertEqual(got, {"total": 2, "keys": ["row:a", "row:b"]})

    async def test_get_refuses_a_bad_limit_or_offset(self) -> None:
        await self._call("worklist_create", name="job", goal="g")
        self.assertIn("limit", await self._error("worklist_get", name="job", limit=0))
        self.assertIn("offset", await self._error("worklist_get", name="job", offset=-1))
        self.assertIn("limit", await self._error("worklist_get", name="job", limit=True))

    async def test_put_moves_the_manifest_update_time(self) -> None:
        created = (await self._call("worklist_create", name="job", goal="g"))["manifest"]
        with open(self._path("job", "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({**created, "updated_ts": "2026-01-01T00:00:00Z"}, fh)
        self.tools = self._tools(retention_days=0)

        put = await self._call("worklist_put", name="job", entries=[{"key": "k", "value": 1}])

        with open(self._path("job", "manifest.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["updated_ts"], put["updated_ts"])

    async def test_list_shows_each_worklist(self) -> None:
        await self._call("worklist_create", name="b-job", goal="second")
        await self._call("worklist_create", name="a-job", goal="first")
        await self._call("worklist_put", name="a-job", entries=[{"key": "k", "value": 1}])

        listed = (await self._call("worklist_list"))["worklists"]

        self.assertEqual([w["name"] for w in listed], ["a-job", "b-job"])
        self.assertEqual(listed[0]["goal"], "first")
        self.assertEqual(listed[0]["live_keys"], 1)
        self.assertEqual(listed[1]["live_keys"], 0)

    async def test_remove_deletes_the_folder(self) -> None:
        await self._call("worklist_create", name="job", goal="g")

        await self._call("worklist_remove", name="job")

        self.assertFalse(os.path.exists(self._path("job")))
        self.assertIn("no worklist named 'job'", await self._error("worklist_remove", name="job"))
        self.assertIn("no worklist named", await self._error("worklist_get", name="job"))

    async def test_compaction_keeps_live_keys_and_their_times(self) -> None:
        await self._call("worklist_create", name="job", goal="g")
        await self._call("worklist_put", name="job", entries=[{"key": "keep", "value": 1}])
        [kept] = self._log("job")
        churn = [{"key": f"tmp:{n}", "value": n} for n in range(20)] + [
            {"key": f"tmp:{n}", "value": None} for n in range(20)
        ]
        for _ in range(2):
            await self._call("worklist_put", name="job", entries=churn)
        self.assertEqual(len(self._log("job")), 81)

        # 121 lines for one live key: past 100 lines and four times the live keys.
        await self._call("worklist_put", name="job", entries=churn)

        self.assertEqual(self._log("job"), [kept])

    async def test_concurrent_puts_all_land(self) -> None:
        await self._call("worklist_create", name="job", goal="g")

        await asyncio.gather(
            *(
                self._call(
                    "worklist_put",
                    name="job",
                    entries=[{"key": f"k:{n}:{i}", "value": i} for i in range(30)],
                )
                for n in range(6)
            )
        )

        got = await self._call("worklist_get", name="job", keys_only=True)
        self.assertEqual(got["total"], 180)

    async def test_stale_worklists_go_on_the_next_call(self) -> None:
        await self._call("worklist_create", name="old", goal="g")
        await self._call("worklist_create", name="new", goal="g")
        path = self._path("old", "manifest.json")
        with open(path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({**manifest, "updated_ts": "2000-01-01T00:00:00Z"}, fh)

        listed = (await self._call("worklist_list"))["worklists"]

        self.assertEqual([w["name"] for w in listed], ["new"])
        self.assertFalse(os.path.exists(self._path("old")))


if __name__ == "__main__":
    unittest.main()
