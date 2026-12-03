"""Board compaction: one summary per board, at the companion's threshold."""

from __future__ import annotations

import unittest
from typing import Any

from conftest import build_test_stores
from mash.core.llm import LLMProvider
from mash.core.llm.types import LLMContentBlock, LLMRequest, LLMResponse, LLMTokenUsage
from mash.memory.board import (
    board_stats,
    compact_board,
    entry_author,
    entry_kind,
    entry_tokens,
    render_board,
)

SESSION = "conv-1"


class _Summarizer(LLMProvider):
    def __init__(self) -> None:
        self.inputs: list[str] = []

    @property
    def model(self) -> str:
        return "summarizer"

    async def send(self, request: LLMRequest) -> LLMResponse:
        self.inputs.append(request.messages[0].content[0].data["text"])
        return LLMResponse(
            thought_summary="",
            text="the summary",
            tool_calls=[],
            content_blocks=[LLMContentBlock.text("the summary")],
            stop_reason="end_turn",
            usage=LLMTokenUsage(input_tokens=500, output_tokens=12, total_tokens=512),
        )

    def set_event_logger(self, logger, agent_id: str) -> None:
        del logger, agent_id


class _BoardTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        _, self.store = build_test_stores()
        self.llm = _Summarizer()

    async def _entry(self, name: str, agent_id: str, tokens: int, **metadata: Any) -> None:
        await self.store.append_entry(
            trace_id=name,
            session_id=SESSION,
            agent_id=agent_id,
            user_message=f"asked {name}",
            agent_response=f"{agent_id} answered {name}",
            signals={},
            context_tokens=tokens,
            tokens=tokens,
            metadata=metadata or None,
        )

    async def _compact(self, trace_id: str = "sum", **kwargs: Any) -> Any:
        return await compact_board(
            self.store,
            self.llm,
            session_id=SESSION,
            agent_id="companion",
            trace_id=trace_id,
            threshold=kwargs.pop("threshold", 100),
            max_tokens=1000,
            temperature=0.0,
            **kwargs,
        )


class BoardCompactionTests(_BoardTestCase):
    async def test_below_the_threshold_nothing_is_written(self) -> None:
        await self._entry("e1", "inbox", 60)
        await self._entry("e2", "fudge", 39)

        self.assertIsNone(await self._compact())
        self.assertEqual(self.llm.inputs, [])

    async def test_at_the_threshold_one_summary_covers_the_board(self) -> None:
        await self._entry("e1", "inbox", 60)
        await self._entry("e2", "fudge", 40)

        summary = await self._compact()

        self.assertEqual(summary["seq"], 3)
        self.assertEqual(summary["agent_id"], "companion")
        self.assertEqual(summary["agent_response"], "the summary")
        self.assertEqual(summary["metadata"]["covers"], [1, 2])
        # The summary's size is its text on the board; the count starts again.
        size = entry_tokens(
            agent_id="companion",
            user_message="[summary of entries 1-2]",
            agent_response="the summary",
            metadata=summary["metadata"],
        )
        self.assertEqual((summary["tokens"], summary["board_tokens"]), (size, size))
        # The summary's model call is on record in its metadata.
        self.assertEqual(summary["metadata"]["usage"]["output"], 12)
        self.assertIn("duration_ms", summary["metadata"])
        [text] = self.llm.inputs
        self.assertIn("[entry 1 · inbox]\nUser: asked e1\ninbox: inbox answered e1", text)
        self.assertIn("[entry 2 · fudge]", text)
        # Running it again (a recovered request) writes nothing more.
        self.assertIsNone(await self._compact())
        self.assertEqual(len(await self.store.read_entries(SESSION)), 3)

    async def test_the_next_summary_covers_the_previous_one_and_after(self) -> None:
        await self._entry("e1", "inbox", 100)
        await self._compact("sum-1")
        await self._entry("e3", "fudge", 95)

        summary = await self._compact("sum-2")

        self.assertEqual(summary["metadata"]["covers"], [2, 3])
        self.assertIn("summary of the entries before it", self.llm.inputs[-1])
        self.assertNotIn("asked e1", self.llm.inputs[-1])

    async def test_manual_compaction_ignores_the_threshold(self) -> None:
        await self._entry("e1", "inbox", 1)

        summary = await self._compact(reason="manual")

        self.assertEqual(summary["metadata"]["reason"], "manual")
        self.assertIsNone(await self._compact("again", reason="manual"))

    async def test_a_threshold_of_zero_never_compacts(self) -> None:
        await self._entry("e1", "inbox", 10_000)
        self.assertIsNone(await self._compact(threshold=0))

    def test_render_board_labels_failed_and_workflow_entries(self) -> None:
        text = render_board(
            [
                {
                    "seq": 1,
                    "agent_id": "inbox",
                    "user_message": "hi",
                    "agent_response": "",
                    "metadata": {"type": "failed_request", "error": {"error": "boom"}},
                },
                {
                    "seq": 2,
                    "agent_id": "companion",
                    "user_message": "import",
                    "agent_response": "ran",
                    "metadata": {"type": "workflow_result"},
                },
            ]
        )
        self.assertIn("[entry 1 · inbox · failed]\n<failed_request>", text)
        self.assertIn("[entry 2 · companion · workflow run]\nUser: import\ncompanion: ran", text)

    def test_render_board_labels_a_workflow_exit_and_names_the_workflow_as_speaker(self) -> None:
        text = render_board(
            [
                {
                    "seq": 3,
                    "agent_id": "shopper",
                    "user_message": "Workflow 'watch' run r-1 exited: done.",
                    "agent_response": "The TV is under $1000.",
                    "metadata": {"source": "workflow"},
                }
            ]
        )
        self.assertIn(
            "[entry 3 · shopper · workflow exit]\nWorkflow: Workflow 'watch' run r-1 exited: done.",
            text,
        )


class BoardStatsTests(_BoardTestCase):
    """The board in numbers: size, headroom, last summary, share by author."""

    async def _stats(self, threshold: int = 1000) -> dict[str, Any]:
        return board_stats(await self.store.read_board(SESSION), threshold=threshold)

    async def test_an_empty_board(self) -> None:
        stats = await self._stats()
        self.assertEqual(
            (stats["board_tokens"], stats["headroom"], stats["last_seq"]), (0, 1000, 0)
        )
        self.assertIsNone(stats["last_summary"])
        self.assertEqual(stats["by_author"], [])

    async def test_each_author_fills_its_share_and_workflows_count_apart(self) -> None:
        await self._entry("e1", "inbox", 60)
        await self._entry("e2", "fudge", 30)
        await self._entry("e3", "inbox", 90)
        await self._entry("e4", "companion", 20, type="workflow_result", workflow_id="imports")
        await self._entry("e5", "fudge", 0, type="failed_request", error={"error": "boom"})

        stats = await self._stats()

        self.assertEqual((stats["board_tokens"], stats["headroom"]), (200, 800))
        self.assertEqual(stats["entries_since_summary"], 5)
        self.assertEqual(
            [(r["author"], r["kind"], r["entries"], r["tokens"], r["largest"])
             for r in stats["by_author"]],
            [("inbox", "agent", 2, 150, 90), ("fudge", "agent", 2, 30, 30),
             ("imports", "workflow", 1, 20, 20)],
        )
        self.assertEqual(sum(r["tokens"] for r in stats["by_author"]), stats["board_tokens"])
        self.assertAlmostEqual(stats["by_author"][0]["share"], 0.75)

    async def test_after_a_summary_the_board_restarts_from_it(self) -> None:
        await self._entry("e1", "inbox", 100)
        summary = await self._compact()
        await self._entry("e3", "fudge", 40)

        stats = await self._stats(threshold=100)

        size = summary["tokens"]
        self.assertEqual(stats["board_tokens"], size + 40)
        self.assertEqual(stats["headroom"], 100 - size - 40)
        self.assertEqual(stats["entries_since_summary"], 1)
        self.assertEqual(
            {k: stats["last_summary"][k] for k in ("seq", "covers", "reason", "tokens")},
            {"seq": 2, "covers": [1, 1], "reason": "auto", "tokens": size},
        )
        self.assertEqual(
            sorted((r["author"], r["kind"], r["tokens"]) for r in stats["by_author"]),
            [("fudge", "agent", 40), ("summary", "summary", size)],
        )

    async def test_compaction_off_has_no_headroom(self) -> None:
        await self._entry("e1", "inbox", 10)
        stats = await self._stats(threshold=0)
        self.assertIsNone(stats["headroom"])


class WorkflowEntryTests(unittest.TestCase):
    def test_a_run_report_is_a_workflow_entry_its_workflow_wrote(self) -> None:
        report = {
            "seq": 4,
            "agent_id": "companion",
            "user_message": "Workflow 'import' run r-1 exited: done. Last output: {}",
            "agent_response": "Imported 12 rows.",
            "metadata": {"type": "workflow_report", "workflow_id": "import", "source": "workflow"},
        }
        self.assertEqual(entry_kind(report), "workflow")
        self.assertEqual(entry_author(report), "import")
        self.assertEqual(
            render_board([report]),
            "[entry 4 · companion · workflow exit]\n"
            "Workflow: Workflow 'import' run r-1 exited: done. Last output: {}\n"
            "companion: Imported 12 rows.",
        )
