"""Argument references: ``$worklist`` and ``$file``, filled from a real folder."""

from __future__ import annotations

import os
import unittest
from typing import Any

from mash.tools.refs import RefError, fill_refs, has_refs
from tests.mash.tools.test_worklist import _Harness


class RefTests(_Harness):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self._call("worklist_create", name="job", goal="g")
        await self._call(
            "worklist_put",
            name="job",
            entries=[{"key": f"decision:{n:03d}", "value": {"n": n}} for n in (2, 0, 1, 3)]
            + [{"key": "decision:003", "value": None}, {"key": "row:x", "value": "r"}],
        )

    async def _fill(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await fill_refs(host_api_url="http://host", token="tok", arguments=arguments)

    def _write(self, path: str, text: str) -> None:
        full = os.path.join(self.folder, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(text)

    async def test_a_worklist_reference_becomes_the_values_sorted_by_key(self) -> None:
        ref = {"$worklist": {"name": "job", "prefix": "decision:"}}

        filled = await self._fill({"account": "a", "decisions": ref})

        self.assertEqual(filled, {"account": "a", "decisions": [{"n": 0}, {"n": 1}, {"n": 2}]})

    async def test_offset_and_limit_cut_the_worklist_values(self) -> None:
        ref = {"$worklist": {"name": "job", "prefix": "decision:", "offset": 1, "limit": 1}}

        filled = await self._fill({"decisions": ref})

        self.assertEqual(filled["decisions"], [{"n": 1}])

    async def test_a_missing_worklist_or_prefix_is_an_error(self) -> None:
        with self.assertRaisesRegex(RefError, "^d: no worklist named 'gone'"):
            await self._fill({"d": {"$worklist": {"name": "gone", "prefix": "x"}}})
        with self.assertRaisesRegex(RefError, "starts with 'nope:'"):
            await self._fill({"d": {"$worklist": {"name": "job", "prefix": "nope:"}}})
        with self.assertRaisesRegex(RefError, "prefix"):
            await self._fill({"d": {"$worklist": {"name": "job"}}})

    async def test_a_json_file_becomes_its_value(self) -> None:
        self._write("out/save.json", '{"ids": ["t1", "t2"], "category": "Commute"}')

        filled = await self._fill({"plan": {"$file": "out/save.json"}, "dry_run": False})

        self.assertEqual(
            filled, {"plan": {"ids": ["t1", "t2"], "category": "Commute"}, "dry_run": False}
        )

    async def test_a_jsonl_file_becomes_the_list_of_its_lines(self) -> None:
        self._write("save.jsonl", '{"id": "t1"}\n\n{"id": "t2"}\n')

        filled = await self._fill({"decisions": {"$file": "save.jsonl"}})

        self.assertEqual(filled["decisions"], [{"id": "t1"}, {"id": "t2"}])

    async def test_a_jsonl_file_fills_worklist_put(self) -> None:
        self._write("entries.jsonl", '{"key": "save:001", "value": {"id": "t1"}}\n')
        args = await self._fill({"name": "job", "entries": {"$file": "entries.jsonl"}})

        await self._call("worklist_put", **args)

        got = await self._call("worklist_get", name="job", prefix="save:")
        self.assertEqual(got["entries"]["save:001"]["value"], {"id": "t1"})

    async def test_a_bad_file_reference_is_an_error(self) -> None:
        self._write("notes.txt", "hello")
        self._write("bad.json", "{oops")
        self._write("bad.jsonl", '{"id": 1}\nnope\n')
        cases = [
            ("notes.txt", "reads .json or .jsonl files"),
            ("missing.json", "cannot read missing.json: no such file"),
            ("bad.json", "bad.json is not valid JSON"),
            ("bad.jsonl", "bad.jsonl line 2 is not valid JSON"),
        ]
        for path, message in cases:
            with self.assertRaisesRegex(RefError, f"^d: .*{message}"):
                await self._fill({"d": {"$file": path}})
        with self.assertRaisesRegex(RefError, "must be a path"):
            await self._fill({"d": {"$file": 3}})

    def test_only_a_bare_top_level_reference_counts(self) -> None:
        self.assertTrue(has_refs({"d": {"$worklist": {"name": "j", "prefix": "p"}}}))
        self.assertTrue(has_refs({"d": {"$file": "x.json"}}))
        self.assertFalse(has_refs({"d": {"$worklist": {}, "other": 1}}))
        self.assertFalse(has_refs({"d": {"$file": "x.json", "other": 1}}))
        self.assertFalse(has_refs({"d": [{"$file": "x.json"}]}))
        self.assertFalse(has_refs(None))


if __name__ == "__main__":
    unittest.main()
