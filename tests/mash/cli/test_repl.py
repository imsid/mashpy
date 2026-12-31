"""The REPL loop, run on a pipe against a scripted host."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

from mash.cli.client import MashHostClientError
from mash.cli.commands import Command
from tests.mash.cli.repl_harness import (
    CTRL_C,
    CTRL_D,
    CTRL_O,
    DOWN,
    ENTER,
    UP,
    FakeHost,
    Gate,
    ReplDriver,
    ack,
    cancelled,
    chat_end,
    completed,
    delta,
    failed,
    interaction,
    run_repl,
    tool_end,
    tool_start,
    trace,
)


def run(script, host: FakeHost, **kwargs: Any) -> ReplDriver:
    return asyncio.run(run_repl(script, host, **kwargs))


def simple(text: str = "Hello there.") -> list[Any]:
    return [chat_end("response", text=text), completed(text, session_id="s-1")]


# --- sending a message -----------------------------------------------------


def test_a_message_is_submitted_for_the_user_and_its_answer_printed() -> None:
    host = FakeHost()
    host.script("r-1", *simple("Hello there."))

    async def script(d: ReplDriver) -> None:
        await d.say("hello")

    d = run(script, host)
    [event_id] = host.events
    assert host.submitted == [
        {"message": "hello", "session_id": "s-1",
         "app_id": "app-1", "policy_id": "p-1", "request_id": "r-1", "event_id": event_id}
    ]
    assert "Hello there." in d.output
    assert d.repl.context.last_request_id == "r-1"
    assert host.stream_calls == [("companion", "r-1", 0)]


def test_a_message_goes_to_the_host_and_the_companion_is_followed() -> None:
    host = FakeHost()
    host.script("r-1", *simple())

    async def script(d: ReplDriver) -> None:
        await d.say("hello")

    d = run(script, host)
    assert "host_id" not in host.submitted[0]
    assert host.stream_calls == [("companion", "r-1", 0)]
    assert d.repl.context.agent_id == "companion"
    assert "app-1 · p-1" in d.output.splitlines()[0]


def test_a_multi_line_message_is_sent_whole() -> None:
    host = FakeHost()
    host.script("r-1", *simple())

    async def script(d: ReplDriver) -> None:
        await d.say("first line\x1b\rsecond line")

    run(script, host)
    assert host.submitted[0]["message"] == "first line\nsecond line"


def test_the_session_id_of_the_completed_request_is_adopted() -> None:
    host = FakeHost()
    host.script("r-1", chat_end("response", text="hi"), completed("hi", session_id="s-new"))
    host.script("r-2", chat_end("response", text="again"), completed("again"))

    async def script(d: ReplDriver) -> None:
        await d.say("one")
        await d.say("two")

    d = run(script, host)
    assert d.repl.context.session_id == "s-new"
    assert host.submitted[1]["session_id"] == "s-new"


def test_a_streamed_answer_is_printed_once() -> None:
    host = FakeHost()
    host.script(
        "r-1",
        trace("chat.start"),
        delta("Streamed **answer**.\n\n"),
        delta("Second paragraph."),
        chat_end("response", text="Streamed **answer**.\n\nSecond paragraph."),
        completed("Streamed **answer**.\n\nSecond paragraph."),
    )

    async def script(d: ReplDriver) -> None:
        await d.say("hello")

    d = run(script, host)
    assert d.output.count("Streamed answer.") == 1
    assert d.output.count("Second paragraph.") == 1


def test_an_answer_that_did_not_stream_is_printed_when_the_request_ends() -> None:
    host = FakeHost()
    host.script("r-1", chat_end("response", text="Whole answer."), completed("Whole answer."))

    async def script(d: ReplDriver) -> None:
        await d.say("hello")

    assert run(script, host).output.count("Whole answer.") == 1


def test_a_request_with_no_text_says_so() -> None:
    host = FakeHost()
    host.script("r-1", chat_end("response"), completed(""))

    async def script(d: ReplDriver) -> None:
        await d.say("hello")

    assert "(no response)" in run(script, host).output


def test_tool_calls_print_one_line_each_before_the_answer() -> None:
    host = FakeHost()
    host.script(
        "r-1",
        chat_end("tool_call", tool_calls=[{"id": "t1", "name": "search", "arguments": {"q": "x"}}]),
        tool_start("t1", "search", {"q": "x"}),
        tool_end("t1", "search", duration_ms=2500),
        chat_end("response", text="Found it."),
        completed("Found it."),
    )

    async def script(d: ReplDriver) -> None:
        await d.say("find x")

    lines = [line.rstrip() for line in run(script, host).output.splitlines()]
    assert lines.index("  ✓ search(q=x) 2.5s") < lines.index("Found it.")


def test_the_calls_stamped_preview_replaces_the_default() -> None:
    host = FakeHost()
    host.script(
        "r-1",
        tool_start("t1", "search", {"q": "x"}, preview="Searching for x"),
        tool_end("t1", "search"),
        *simple(),
    )

    async def script(d: ReplDriver) -> None:
        await d.say("find x")

    d = run(script, host)
    assert "  ✓ Searching for x" in d.output


def test_a_failed_request_prints_its_error_and_the_repl_goes_on() -> None:
    host = FakeHost()
    host.script("r-1", failed("model overloaded"))
    host.script("r-2", *simple("Second worked."))

    async def script(d: ReplDriver) -> None:
        await d.say("one")
        await d.say("two")

    out = run(script, host).output
    assert "✗ model overloaded" in out
    assert "Second worked." in out


def test_a_stream_that_breaks_is_reported_and_the_repl_goes_on() -> None:
    host = FakeHost()
    host.script("r-1", trace("chat.start"), MashHostClientError("connection lost"))
    host.script("r-2", *simple("Still here."))

    async def script(d: ReplDriver) -> None:
        await d.say("one")
        await d.say("two")

    out = run(script, host).output
    assert "✗ connection lost" in out
    assert "Still here." in out


def test_a_submit_that_fails_is_reported() -> None:
    host = FakeHost()

    def refuse(*args: Any, **kwargs: Any) -> str:
        raise MashHostClientError("agent is disabled", status_code=409)

    host.post_event = refuse  # type: ignore[method-assign]

    async def script(d: ReplDriver) -> None:
        d.type("hello" + ENTER)
        await d.until(lambda: "agent is disabled" in d.output)

    assert "Error: agent is disabled" in run(script, host).output


# --- @agent -----------------------------------------------------------------

AGENTS = [
    {"agent_id": "builder", "metadata": {"display_name": "Builder"}},
    {"agent_id": "pilot", "metadata": {"display_name": "Pilot"}},
]


def test_an_at_agent_message_goes_to_that_agent() -> None:
    host = FakeHost()
    host.agents = AGENTS
    host.script("r-1", *simple())

    async def script(d: ReplDriver) -> None:
        await d.say("@pilot fly it")

    d = run(script, host)
    assert [(s["message"], s["agent_id"]) for s in host.submitted] == [("fly it", "pilot")]
    assert "› @pilot fly it" in d.output


def test_the_at_menu_lists_the_hosts_agents() -> None:
    host = FakeHost()
    host.agents = AGENTS

    async def script(d: ReplDriver) -> None:
        await d.until(lambda: d.repl._agents is not None)

    d = run(script, host)
    assert d.repl._agents == [("builder", "Builder"), ("pilot", "Pilot")]


def test_an_unknown_at_agent_is_refused_before_anything_is_posted() -> None:
    host = FakeHost()
    host.agents = AGENTS

    async def script(d: ReplDriver) -> None:
        d.type("@nobody fly it" + ENTER)
        await d.until(lambda: "nobody" in d.output)

    out = run(script, host).output
    assert "Error: '@nobody' is not one of the host's agents: @builder, @pilot" in out
    assert "› @nobody" not in out
    assert host.submitted == []


def test_a_queued_and_a_retried_at_agent_message_keep_their_agent() -> None:
    host = FakeHost()
    host.agents = AGENTS
    gate = Gate()
    host.script("r-1", trace("chat.start"), gate, *simple("First."))
    host.script("r-2", *simple("Second."))
    host.script("r-3", *simple("Third."))

    async def script(d: ReplDriver) -> None:
        d.type("one" + ENTER)
        await d.until(d.repl.running)
        d.type("@pilot two" + ENTER)
        await d.until(lambda: d.repl.queue == ["@pilot two"])
        gate.open()
        await d.until(lambda: ("companion", "r-2", 0) in host.stream_calls)
        await d.idle()
        await d.command("/retry")
        await d.idle()

    run(script, host)
    assert [(s["message"], s.get("agent_id")) for s in host.submitted] == [
        ("one", None), ("two", "pilot"), ("two", "pilot"),
    ]


def test_a_command_sends_a_message_with_metadata_like_any_other() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", trace("chat.start"), gate, *simple("First."))
    host.script("r-2", *simple("When suits you?"))
    host.script("r-3", *simple("When suits you, again?"))
    host.script("r-4", *simple("Plain."))

    async def demo(ctx, args: list[str]) -> None:
        await ctx.send(" ".join(args) or "Book a demo", metadata={"command": "demo"})

    async def script(d: ReplDriver) -> None:
        d.repl.register_command(Command(name="demo", help="Book a demo", handler=demo))
        d.type("one" + ENTER)
        await d.until(d.repl.running)
        d.type("/demo" + ENTER)
        await d.until(lambda: d.repl.queue == ["Book a demo"])
        gate.open()
        await d.until(lambda: ("companion", "r-2", 0) in host.stream_calls)
        await d.idle()
        await d.command("/retry")
        await d.idle()
        d.type("two" + ENTER)
        await d.until(lambda: len(host.submitted) == 4)
        await d.idle()

    driver = run(script, host)
    assert [(s["message"], s.get("metadata")) for s in host.submitted] == [
        ("one", None),
        ("Book a demo", {"command": "demo"}),
        ("Book a demo", {"command": "demo"}),
        ("two", None),
    ]
    assert "When suits you?" in driver.output


def test_retry_in_a_resumed_session_sends_the_last_messages_metadata() -> None:
    host = FakeHost()
    host.past("s-old", "Book a demo", "p-1", *simple("When suits you?"),
              metadata={"command": "demo"})
    host.script("r-1", *simple("When suits you, again?"))

    async def script(d: ReplDriver) -> None:
        await d.command("/retry")
        await d.idle()

    run(script, host, target={"session_id": "s-old", "resumed": True})
    assert [(s["message"], s.get("metadata")) for s in host.submitted] == [
        ("Book a demo", {"command": "demo"}),
    ]


# --- detail level ----------------------------------------------------------


def test_the_debug_flag_starts_at_the_detail_level() -> None:
    host = FakeHost()
    host.script(
        "r-1",
        chat_end("response", text="Hi.", input_tokens=1200, output_tokens=40, duration_ms=900),
        completed("Hi."),
    )

    async def script(d: ReplDriver) -> None:
        await d.say("hello")

    out = run(script, host, debug=True).output
    assert "step 1 · response · 1.2k in / 40 out · 0.9s" in out
    assert "1 step · 0 tools · 1.2k tokens" in out


def test_the_status_bar_shows_the_sessions_input_output_and_cached_tokens() -> None:
    host = FakeHost()
    host.session = {
        "total_tokens": 61_800,
        "usage": {"input_tokens": 58_000, "output_tokens": 3800, "cache_read_tokens": 30_000},
    }
    host.script("r-1", *simple())
    bar: list[str] = []

    async def script(d: ReplDriver) -> None:
        await d.say("hello")
        bar.append("".join(text for _, text in d.repl._toolbar()))

    run(script, host)
    assert "58k in · 3.8k out · 30k cached" in bar[0]
    assert "61.8k" not in bar[0] and "62k tokens" not in bar[0]


def test_ctrl_o_switches_the_detail_level() -> None:
    host = FakeHost()
    host.script("r-1", chat_end("response", text="One.", input_tokens=10, output_tokens=1), completed("One."))
    host.script("r-2", chat_end("response", text="Two.", input_tokens=10, output_tokens=1), completed("Two."))

    async def script(d: ReplDriver) -> None:
        await d.say("one")
        assert "step 1" not in d.output
        d.type(CTRL_O)
        await d.until(lambda: d.repl.detail)
        await d.say("two")

    assert "step 1 · response" in run(script, host).output


# --- cancel, exit, queue ---------------------------------------------------


def test_ctrl_c_cancels_the_running_request() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", trace("chat.start"), gate, cancelled())

    async def script(d: ReplDriver) -> None:
        d.type("long task" + ENTER)
        await d.until(d.repl.running)
        d.type(CTRL_C)
        await d.until(lambda: host.cancelled == [("companion", "r-1")])
        gate.open()
        await d.idle()

    out = run(script, host).output
    assert "Request cancelled." in out
    assert "Bye." in out


def test_ctrl_c_with_text_typed_clears_the_input_and_cancels_nothing() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", trace("chat.start"), gate, *simple())
    host.script("r-2", *simple("Second."))

    async def script(d: ReplDriver) -> None:
        d.type("long task" + ENTER)
        await d.until(d.repl.running)
        d.type("half a thought" + CTRL_C)
        await asyncio.sleep(0.1)
        assert host.cancelled == []
        gate.open()
        await d.idle()
        # The cleared text is gone: only what is typed now is sent.
        await d.say("next")

    run(script, host)
    assert [s["message"] for s in host.submitted] == ["long task", "next"]


def test_ctrl_c_twice_at_an_idle_prompt_leaves() -> None:
    host = FakeHost()

    async def script(d: ReplDriver) -> None:
        d.type(CTRL_C)
        await asyncio.sleep(0.1)
        assert not d.task.done()
        d.type(CTRL_C)
        await asyncio.wait_for(d.task, timeout=5)

    assert "Bye." in run(script, host).output


def test_a_message_typed_while_a_request_runs_is_sent_after_it() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", trace("chat.start"), gate, *simple("First."))
    host.script("r-2", *simple("Second."))

    async def script(d: ReplDriver) -> None:
        d.type("one" + ENTER)
        await d.until(d.repl.running)
        d.type("two" + ENTER)
        await d.until(lambda: d.repl.queue == ["two"])
        # Posted at once: it waits in the session's queue on the host.
        assert len(host.submitted) == 2
        assert host.stream_calls == [("companion", "r-1", 0)]
        gate.open()
        await d.until(lambda: ("companion", "r-2", 0) in host.stream_calls)
        await d.idle()

    out = run(script, host).output
    assert [s["message"] for s in host.submitted] == ["one", "two"]
    assert out.index("First.") < out.index("Second.")


def test_up_on_an_empty_input_takes_the_last_queued_message_back() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", trace("chat.start"), gate, *simple())
    host.script("r-3", *simple())

    async def script(d: ReplDriver) -> None:
        d.type("one" + ENTER)
        await d.until(d.repl.running)
        d.type("two" + ENTER)
        await d.until(lambda: d.repl.queue == ["two"])
        d.type(UP)
        await d.until(lambda: d.repl.queue == [])
        d.type(" and three" + ENTER)
        await d.until(lambda: d.repl.queue == ["two and three"])
        gate.open()
        await d.until(lambda: ("companion", "r-3", 0) in host.stream_calls)
        await d.idle()

    run(script, host)
    # "two" was posted, then its event cancelled when it was taken back.
    assert host.cancelled == [("companion", "r-2")]
    assert [s["message"] for s in host.submitted] == ["one", "two", "two and three"]


def test_leaving_while_a_request_runs_says_it_keeps_running() -> None:
    host = FakeHost()
    host.script("abcdef123456", trace("chat.start"), Gate())
    host.request_ids = ["abcdef123456"]

    async def script(d: ReplDriver) -> None:
        d.type("long task" + ENTER)
        await d.until(d.repl.running)
        d.type(CTRL_D)
        await asyncio.wait_for(d.task, timeout=5)

    out = run(script, host).output
    assert "[abcdef12] is still running on the host." in out
    assert host.cancelled == []


# --- slash commands ---------------------------------------------------------


def test_a_slash_command_runs_and_an_unknown_one_is_named() -> None:
    host = FakeHost()

    async def script(d: ReplDriver) -> None:
        await d.say("/help")
        await d.say("/nope")

    out = run(script, host).output
    assert "/feedback" in out
    assert "Unknown command: /nope" in out
    assert host.submitted == []


def test_exit_leaves_the_repl() -> None:
    host = FakeHost()

    async def script(d: ReplDriver) -> None:
        d.type("/exit" + ENTER)
        await asyncio.wait_for(d.task, timeout=5)

    assert "Bye." in run(script, host).output


def test_a_command_that_raises_is_reported() -> None:
    host = FakeHost()

    def boom(agent_id: str, session_id: str) -> dict[str, Any]:
        raise MashHostClientError("no such session")

    async def script(d: ReplDriver) -> None:
        with patch.object(host, "get_session", boom):
            await d.say("/usage")

    assert "Command failed: no such session" in run(script, host).output


# --- workflows started by the companion ---------------------------------------


def test_a_sent_paste_is_printed_as_its_placeholder_and_sent_in_full() -> None:
    host = FakeHost()
    host.script("r-1", *simple("Read it."))
    block = "\n".join(f"line {n}" for n in range(50))

    async def script(d: ReplDriver) -> None:
        d.type("see: \x1b[200~" + block + "\x1b[201~" + ENTER)
        await d.until(lambda: host.submitted)
        await d.idle()

    out = run(script, host).output
    assert "› see: [pasted 50 lines #1]" in out
    assert "line 49" not in out
    assert host.submitted[0]["message"] == "see: " + block


def test_the_unfinished_block_is_drawn_above_the_live_row() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", delta("Done paragraph.\n\nStill wri"), gate, delta("ting."),
                chat_end("response"), completed("Done paragraph.\n\nStill writing."))

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(lambda: d.repl.running() and d.repl.foreground.tail == "Still wri")
        live = "".join(text for _, text in d.repl._message())
        assert live.index("Still wri") < live.index("answering")
        assert "Done paragraph." not in live
        gate.open()
        await d.idle()

    out = run(script, host).output
    # The message is printed once, when it is sent, then each block once.
    assert out.count("› go") == 1
    assert out.count("Done paragraph.") == 1
    assert out.count("Still writing.") == 1
    assert out.index("› go") < out.index("Done paragraph.") < out.index("Still writing.")


def _piped(lines: str, host: FakeHost) -> str:
    import io

    from rich.console import Console

    from mash.cli.render import rich_theme
    from mash.cli.session import Repl, Target

    buffer = io.StringIO()
    repl = Repl(
        host,  # type: ignore[arg-type]
        Target(api_base_url="http://host", session_id="s-1", app_id="app-1", policy_id="p-1"),
        console=Console(file=buffer, width=100, force_terminal=False, color_system=None,
                        theme=rich_theme()),
    )
    with patch("mash.cli.session.sys.stdin", io.StringIO(lines)):
        asyncio.run(repl.run_async())
    return buffer.getvalue()


def test_piped_input_runs_one_line_at_a_time() -> None:
    host = FakeHost()
    host.script("r-1", *simple("First."))
    host.script("r-2", chat_end("response", text="Second."), completed("Second."))
    out = _piped("one\n\n/keys\ntwo\n/exit\nnever sent\n", host)
    assert [s["message"] for s in host.submitted] == ["one", "two"]
    lines = [line.rstrip() for line in out.splitlines()]
    # Each request ends before the next line is read.
    assert lines.index("First.") < lines.index("› /keys") < lines.index("› two")
    assert lines.index("› two") < lines.index("Second.") < lines.index("Bye.")
    assert "› never sent" not in lines


def test_piped_input_ends_at_the_end_of_the_pipe() -> None:
    host = FakeHost()
    host.script("r-1", *simple("Only."))
    out = _piped("one", host)
    assert "Only." in out and "Bye." in out


def test_a_piped_request_that_asks_something_is_cancelled() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", interaction("i-1", "approval", "Approve deploy(env=prod)?"),
                gate, cancelled())
    original = host.cancel_event

    def cancel(session_id: str, event_id: str) -> dict[str, Any]:
        gate.open()
        return original(session_id, event_id)

    host.cancel_event = cancel  # type: ignore[method-assign]
    out = _piped("deploy\n", host)
    assert host.cancelled == [("companion", "r-1")]
    assert host.answers == []
    assert "Approve deploy(env=prod)?" in out
    assert "Input is not a terminal, so this cannot be answered." in out
    assert "Request cancelled." in out


# --- sessions -----------------------------------------------------------------


def _sessions(host: FakeHost) -> None:
    import time as _time

    host.sessions = [
        {"session_id": "s-bills", "first_message": "why was march high",
         "turn_count": 3, "last_activity_at": _time.time() - 7200},
        {"session_id": "s-solar", "first_message": "compare solar quotes",
         "turn_count": 1, "last_activity_at": _time.time() - 3 * 86400},
    ]
    host.past("s-solar", "compare solar quotes", "p-solar",
              chat_end("response", text="Quote B is cheaper."), completed("Quote B is cheaper."))
    host.past("s-bills", "first", "p-b1", chat_end("response", text="one"), completed("one"))
    host.past(
        "s-bills", "why was march high", "p-b2",
        {"event": "request.accepted", "data": {"agent_id": "energy"}},
        tool_start("c1", "read_bills", {"month": "march"}),
        tool_end("c1", "read_bills", content="412 kWh"),
        chat_end("response", text="Heating."),
        completed("Heating."),
    )
    host.past("s-bills", "and april?", "p-b3", chat_end("response", text="Lower."),
              completed("Lower."))


def _traced(agent_id: str, ms: int, tools: int, cached: int, status: str = "completed") -> dict:
    return {
        "agent_id": agent_id,
        "trace_id": f"t-{agent_id}",
        "status": status,
        "duration_ms": ms,
        "step_count": 1,
        "tool_call_count": tools,
        "tokens": {"input_tokens": 2000, "output_tokens": 30, "cache_read_tokens": cached},
    }


def _trace_output(*requests: dict, status: str = "completed") -> tuple[str, list[str]]:
    host = FakeHost()
    analyzed: list[str] = []
    tokens = {"input_tokens": 122_000, "output_tokens": 3100, "cache_read_tokens": 84_000}
    host.list_messages = lambda session_id, limit: [
        {
            "message": "check my [email] and update my journal",
            "status": status,
            "duration_ms": 41_200,
            "tokens": tokens,
            "requests": list(requests),
        }
    ][:limit]

    def analysis(agent_id: str, session_id: str, trace_id: str) -> dict:
        analyzed.append(trace_id)
        return {"analysis": {"timing": {"total_think_ms": 900, "pct_think": 90.0}}}

    host.get_trace_analysis = analysis

    async def script(d: ReplDriver) -> None:
        await d.command("/trace")

    return run(script, host).output, analyzed


def test_trace_shows_every_agent_of_the_last_message() -> None:
    output, analyzed = _trace_output(
        _traced("companion", 700, 0, 0),
        _traced("inbox", 12_000, 6, 1000, status="error"),
        _traced("companion", 900, 0, 1500),
        _traced("journal", 27_600, 24, 1000),
    )
    # The agents that did the work are broken down, not the companion.
    assert analyzed == ["t-inbox", "t-journal"]
    assert "check my [email] and update my journal  ✓ 41.20s" in output
    rows = [line.split() for line in output.splitlines()]
    assert ["Agent", "Time", "Steps", "Tools", "In", "Cached", "Out"] in rows
    assert ["inbox", "✗", "12.00s", "1", "6", "2.0k", "1.0k", "30"] in rows
    assert ["Total", "41.20s", "4", "30", "122k", "84k", "3.1k"] in rows


def test_trace_breaks_down_the_companion_when_it_answered_alone() -> None:
    output, analyzed = _trace_output(_traced("companion", 700, 0, 0), status="cancelled")
    assert analyzed == ["t-companion"]
    assert "cancelled" in output and "Total" not in output


def test_every_agents_reply_prints_when_several_work_on_a_message() -> None:
    def accepted(agent_id: str) -> dict:
        return {"event": "request.accepted", "data": {"agent_id": agent_id}}

    host = FakeHost()
    host.script(
        "r-1",
        accepted("companion"),
        accepted("inbox"),
        delta("Three emails."),
        chat_end("response", text="Three emails."),
        {"event": "agent.completed", "data": {"response": {"text": "Three emails."}}},
        accepted("companion"),
        accepted("journal"),
        delta("Journal updated."),
        chat_end("response", text="Journal updated."),
        completed("Journal updated."),
    )

    async def script(d: ReplDriver) -> None:
        await d.say("check my email and update my journal")
        await d.idle()

    d = run(script, host)
    shown = [
        line.strip()
        for line in d.output.splitlines()
        if any(word in line for word in ("→", "emails.", "updated."))
    ]
    assert shown == ["→ inbox", "Three emails.", "→ journal", "Journal updated."]
    assert d.repl.last_answer == "Journal updated."


def test_a_resumed_session_replays_every_message_as_it_ran() -> None:
    host = FakeHost()
    _sessions(host)
    host.script("r-1", *simple())

    async def script(d: ReplDriver) -> None:
        await d.say("go on")

    d = run(script, host, target={"session_id": "s-bills", "resumed": True,
                                  "title": "why was march high"})
    lines = [line.rstrip() for line in d.output.splitlines() if line.strip()]
    assert lines[0] == "mash · app-1 · p-1 · why was march high · /help for commands"
    # Every message, in order, with its route and tool call, in full.
    assert lines[1:9] == [
        "› first", "one", "› why was march high", "  → energy",
        "  ✓ read_bills(month=march)", "Heating.", "› and april?", "Lower.",
    ]
    assert d.repl.last_answer == "Hello there."
    assert host.submitted[0]["session_id"] == "s-bills"


def test_a_replayed_at_agent_message_shows_as_it_was_typed() -> None:
    host = FakeHost()
    host.past("s-bills", "fly it", "r-0", *simple("Flown."), agent_id="pilot")

    async def script(d: ReplDriver) -> None:
        await d.until(lambda: d.repl.last_answer == "Flown.")

    d = run(script, host, target={"session_id": "s-bills", "resumed": True})
    assert "› @pilot fly it" in d.output
    assert d.repl._last_message == "@pilot fly it"


def test_a_replayed_question_shows_with_the_answer_it_got() -> None:
    host = FakeHost()
    host.past(
        "s-old", "delete the draft", "p-1",
        interaction("i-1", "approval", "Approve delete_file?",
                    tool_calls=[{"id": "c1", "name": "delete_file", "arguments": {"path": "a.md"}}]),
        ack("i-1", "approve"),
        chat_end("response", text="Deleted."),
        completed("Deleted."),
    )

    async def script(d: ReplDriver) -> None:
        await asyncio.sleep(0.05)

    d = run(script, host, target={"session_id": "s-old", "resumed": True})
    assert "Approve delete_file?" in d.output
    assert "  → approve" in d.output
    assert "Deleted." in d.output
    # Replayed, not asked again.
    assert host.answers == []


def test_a_running_event_is_followed_live_after_the_replay() -> None:
    host = FakeHost()
    host.past("s-old", "first", "p-1", chat_end("response", text="one"), completed("one"))
    gate = Gate()
    host.past("s-old", "second", "p-2", chat_end("response", text="Two."), gate,
              completed("Two."), status="running")

    async def script(d: ReplDriver) -> None:
        await d.until(lambda: d.repl.running())
        gate.open()
        await d.until(lambda: not d.repl.running())

    d = run(script, host, target={"session_id": "s-old", "resumed": True})
    lines = [line.rstrip() for line in d.output.splitlines() if line.strip()]
    assert lines[1:5] == ["› first", "one", "› second", "Two."]


def test_resume_picks_one_of_the_apps_sessions() -> None:
    host = FakeHost()
    _sessions(host)
    host.script("r-1", chat_end("response", text="ok"), completed("ok"))

    async def script(d: ReplDriver) -> None:
        d.type("/resume" + ENTER)
        await d.until(lambda: ("list_sessions", ("companion", "app-1", 20)) in host.calls)
        await asyncio.sleep(0.05)
        d.type(DOWN + ENTER)
        await d.until(lambda: d.repl.context.session_id == "s-solar")
        await d.until(lambda: "Quote B is cheaper." in d.output)
        await d.say("go on")

    d = run(script, host)
    assert "· compare solar quotes ·" in d.output
    assert "› compare solar quotes" in d.output
    assert host.submitted[0]["session_id"] == "s-solar"


def test_the_picker_leaves_out_the_current_session() -> None:
    host = FakeHost()
    _sessions(host)

    async def script(d: ReplDriver) -> None:
        d.type("/resume" + ENTER)
        await d.until(lambda: ("list_sessions", ("companion", "app-1", 20)) in host.calls)
        await asyncio.sleep(0.05)
        d.type(ENTER)
        await d.until(lambda: d.repl.context.session_id == "s-bills")
        d.type("/resume" + ENTER)
        await d.until(
            lambda: len([c for c in host.calls if c[0] == "list_sessions"]) == 2
        )
        await asyncio.sleep(0.05)
        # The first row is now the other session, not this one again.
        d.type(ENTER)
        await d.until(lambda: d.repl.context.session_id == "s-solar")

    d = run(script, host)
    assert d.output.count("› why was march high") == 1


def test_resume_can_be_left_with_ctrl_c_and_says_when_there_is_nothing() -> None:
    host = FakeHost()

    async def script(d: ReplDriver) -> None:
        await d.say("/resume")
        _sessions(host)
        d.type("/resume" + ENTER)
        await d.until(lambda: len([c for c in host.calls if c[0] == "list_sessions"]) == 2)
        await asyncio.sleep(0.05)
        d.type(CTRL_C)
        await d.until(lambda: "Kept the current session." in d.output)

    d = run(script, host)
    assert "No earlier sessions." in d.output
    assert d.repl.context.session_id == "s-1"


def test_resume_lists_only_the_sessions_the_app_names() -> None:
    host = FakeHost()

    async def script(d: ReplDriver) -> None:
        _sessions(host)
        d.type("/resume" + ENTER)
        await d.until(lambda: any(c[0] == "session_ids" for c in host.calls))
        await asyncio.sleep(0.05)
        d.type(ENTER)
        await d.until(lambda: d.repl.context.session_id == "s-solar")
        await d.idle()

    d = run(script, host, list_sessions=lambda: ["s-solar"])
    assert ("session_ids", ["s-solar"]) in host.calls
    assert d.repl.context.session_id == "s-solar"


def test_resume_says_so_when_the_app_cannot_list_sessions() -> None:
    host = FakeHost()

    def list_sessions() -> list[str]:
        raise RuntimeError("database is down")

    async def script(d: ReplDriver) -> None:
        await d.say("/resume")

    d = run(script, host, list_sessions=list_sessions)
    assert "Could not list sessions: database is down" in d.output
    assert not any(c[0] == "list_sessions" for c in host.calls)
    assert d.repl.context.session_id == "s-1"


def test_new_starts_a_new_session() -> None:
    host = FakeHost()
    host.script("r-1", *simple())
    host.script("r-2", chat_end("response", text="ok"), completed("ok"))

    async def script(d: ReplDriver) -> None:
        await d.say("one")
        await d.say("/new")
        await d.say("two")

    d = run(script, host)
    assert d.output.count("mash · app-1 · p-1 · /help for commands") == 2
    first, second = (s["session_id"] for s in host.submitted)
    assert first == "s-1" and second not in ("s-1", "")
    assert d.repl.context.session_id == second


def test_new_takes_its_session_id_from_the_app() -> None:
    host = FakeHost()
    host.script("r-1", chat_end("response", text="ok"), completed("ok"))
    made: list[str] = []

    def new_session() -> str:
        made.append("fudge:new")
        return "fudge:new"

    async def script(d: ReplDriver) -> None:
        await d.say("/new")
        await d.say("hello")

    d = run(script, host, new_session=new_session)
    assert made == ["fudge:new"]
    assert d.repl.context.session_id == "fudge:new"
    assert host.submitted[0]["session_id"] == "fudge:new"


def test_new_stays_in_the_session_when_the_app_cannot_make_one() -> None:
    host = FakeHost()

    def new_session() -> str:
        raise RuntimeError("database is down")

    async def script(d: ReplDriver) -> None:
        await d.say("/new")

    d = run(script, host, new_session=new_session)
    assert "Could not start a new session: database is down" in d.output
    assert d.repl.context.session_id == "s-1"
    assert d.output.count("/help for commands") == 1


def test_the_session_cannot_change_while_a_request_runs() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", trace("chat.start"), gate, *simple())

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(d.repl.running)
        await d.command("/new")
        assert d.repl.context.session_id == "s-1"
        gate.open()
        await d.idle()

    assert "A request is running. Wait for it, or press Ctrl-C to cancel it." in run(script, host).output


# --- interactions -------------------------------------------------------------


def _asking(d: ReplDriver):
    return lambda: d.repl._asking is not None


def _approval(host: FakeHost, *before: Any, prompt: str = "Approve deploy(env=prod)?", **extra: Any) -> Gate:
    gate = Gate()
    host.script(
        "r-1",
        *before,
        interaction("i-1", "approval", prompt, **extra),
        gate,
        ack("i-1", "approve"),
        *simple("Deployed."),
    )
    return gate


def _answer_approval(keys: str, *before: Any, **extra: Any) -> tuple[FakeHost, str]:
    host = FakeHost()
    gate = _approval(host, *before, **extra)

    async def script(d: ReplDriver) -> None:
        d.type("deploy it" + ENTER)
        await d.until(_asking(d))
        d.type(keys)
        await d.until(lambda: len(host.answers) == 1)
        gate.open()
        await d.idle()

    return host, run(script, host).output


def test_enter_approves_and_the_answer_is_posted() -> None:
    host, out = _answer_approval(ENTER)
    assert host.answers == [
        {"agent_id": "companion", "request_id": "r-1", "interaction_id": "i-1", "response": "approve"}
    ]
    lines = [line.rstrip() for line in out.splitlines()]
    assert lines.index("Approve deploy(env=prod)?") < lines.index("  → approve")
    assert "Deployed." in out


def test_an_option_is_picked_by_arrow_number_or_first_letter() -> None:
    assert _answer_approval(DOWN + ENTER)[0].answers[0]["response"] == "deny"
    assert _answer_approval("3" + ENTER)[0].answers[0]["response"] == "skip"
    assert _answer_approval("d" + ENTER)[0].answers[0]["response"] == "deny"


def test_an_approval_can_show_all_of_the_calls_it_lists() -> None:
    call = {"id": "t1", "name": "deploy", "arguments": {"env": "prod", "notes": "x" * 300}}
    other = {"id": "t2", "name": "search", "arguments": {"q": "y"}}
    host, out = _answer_approval(
        "4" + ENTER + ENTER,
        chat_end("tool_call", tool_calls=[call, other]),
        tool_calls=[{"id": "t1", "name": "deploy", "preview": "deploy(env=prod)"}],
    )
    lines = [line.rstrip() for line in out.splitlines()]
    # The prompt names the call by its preview; nothing is printed under it.
    assert lines[lines.index("Approve deploy(env=prod)?") + 1].strip() != "deploy(env=prod)"
    # "View the full call" prints every argument of the listed call only.
    assert '"env": "prod"' in out
    assert "x" * 60 in out
    assert '"q": "y"' not in out
    assert host.answers[0]["response"] == "approve"


def test_a_choice_answers_with_the_checked_options() -> None:
    host = FakeHost()
    gate = Gate()
    host.script(
        "r-1",
        interaction("i-1", "choice", "Which months?",
                    schema={"type": "multi_select", "options": ["jan", "feb", "mar"]}),
        gate,
        *simple(),
    )

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(_asking(d))
        d.type(" " + DOWN + DOWN + " " + ENTER)
        await d.until(lambda: len(host.answers) == 1)
        gate.open()
        await d.idle()

    out = run(script, host).output
    assert host.answers[0]["response"] == ["jan", "mar"]
    assert "  → jan, mar" in out


def test_a_choice_with_nothing_checked_answers_with_the_highlighted_option() -> None:
    host = FakeHost()
    gate = Gate()
    host.script(
        "r-1",
        interaction("i-1", "choice", "Which month?",
                    schema={"type": "multi_select", "options": ["jan", "feb"]}),
        gate,
        *simple(),
    )

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(_asking(d))
        d.type(DOWN + ENTER)
        await d.until(lambda: len(host.answers) == 1)
        gate.open()
        await d.idle()

    run(script, host)
    assert host.answers[0]["response"] == ["feb"]


def test_a_question_takes_free_text() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", interaction("i-1", "info", "Which account?", schema={"type": "text"}),
                gate, *simple())

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(_asking(d))
        d.type("the joint one" + ENTER)
        await d.until(lambda: len(host.answers) == 1)
        gate.open()
        await d.idle()

    run(script, host)
    assert host.answers[0]["response"] == "the joint one"


def _browser(keys: str) -> tuple[FakeHost, str, str]:
    host = FakeHost()
    gate = Gate()
    url = "http://127.0.0.1:8000/s/" + "t" * 120 + "/browser/"
    # The interaction carries no link: the REPL asks the host to mint one.
    host.script("r-1", interaction("i-1", "browser", "Sign in to PG&E"), gate, *simple())

    def mint(session_id: str, event_id: str, interaction_id: str) -> dict[str, Any]:
        host.handoffs.append((event_id, interaction_id))
        return {"url": url, "expires_at": 0}

    host.handoff_link = mint  # type: ignore[method-assign]

    async def script(d: ReplDriver) -> None:
        with patch("mash.cli.session.webbrowser.open") as opened:
            d.type("go" + ENTER)
            await d.until(_asking(d))
            opened.assert_called_once_with(url)
            d.type(keys)
            await d.until(lambda: len(host.answers) == 1)
        gate.open()
        await d.idle()

    return host, run(script, host).output, url


def test_a_browser_handoff_prints_and_opens_the_link_then_answers_done() -> None:
    host, out, url = _browser(ENTER)
    assert host.answers[0]["response"] == "done"
    assert host.handoffs == [(next(iter(host.events)), "i-1")]
    # The link is never broken across lines.
    assert f"  Open: {url}" in out.splitlines()


def test_a_browser_handoff_can_be_cancelled() -> None:
    assert _browser(DOWN + ENTER)[0].answers[0]["response"] == "cancel"


def test_ctrl_c_at_an_interaction_cancels_the_request() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", interaction("i-1", "approval", "Approve?"), gate, cancelled())

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(_asking(d))
        d.type(CTRL_C)
        await d.until(lambda: host.cancelled == [("companion", "r-1")])
        gate.open()
        await d.idle()

    out = run(script, host).output
    assert host.answers == []
    assert "Cancelling the request." in out
    assert "Request cancelled." in out


def test_ctrl_c_at_a_question_cancels_the_request() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", interaction("i-1", "info", "Name?"), gate, cancelled())

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(_asking(d))
        d.type("si" + CTRL_C)
        await d.until(lambda: host.cancelled == [("companion", "r-1")])
        gate.open()
        await d.idle()

    assert run(script, host).host.answers == []


def test_ctrl_d_at_an_interaction_leaves_the_repl() -> None:
    host = FakeHost()
    host.script("r-1", interaction("i-1", "approval", "Approve?"), Gate())

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(_asking(d))
        d.type(CTRL_D)
        await asyncio.wait_for(d.task, timeout=5)

    out = run(script, host).output
    assert host.answers == [] and host.cancelled == []
    assert "is still running on the host." in out


def test_a_menu_closes_when_its_interaction_is_answered_elsewhere() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", interaction("i-1", "approval", "Approve?"), gate,
                ack("i-1", "deny"), *simple("Went on."))

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(_asking(d))
        gate.open()
        await d.idle()
        assert d.repl._asking is None

    out = run(script, host).output
    assert "No longer waiting for an answer." in out
    assert "Went on." in out
    assert host.answers == []


def test_a_question_closes_when_its_request_ends() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", interaction("i-1", "info", "Name?"), gate, failed("timed out"))
    host.script("r-2", *simple("Next."))

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(_asking(d))
        gate.open()
        await d.idle()
        await d.say("next")

    out = run(script, host).output
    assert "No longer waiting for an answer." in out
    assert "Next." in out


def test_the_question_says_how_many_more_are_waiting() -> None:
    host = FakeHost()
    gate = Gate()
    host.script(
        "r-1",
        interaction("i-1", "approval", "Approve a(env=prod)?"),
        interaction("i-2", "approval", "Approve b(env=prod)?"),
        gate,
        *simple(),
    )

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(lambda: d.repl._asking is not None and len(d.repl._interactions) == 1)
        d.type(ENTER)
        await d.until(lambda: len(host.answers) == 1)
        await d.until(_asking(d))
        d.type(DOWN + ENTER)
        await d.until(lambda: len(host.answers) == 2)
        gate.open()
        await d.idle()

    out = run(script, host).output
    assert [a["response"] for a in host.answers] == ["approve", "deny"]
    assert "Approve b(env=prod)?" in out


def test_a_draft_survives_an_interaction_that_arrives_while_typing() -> None:
    host = FakeHost()
    start, gate = Gate(), Gate()
    host.script("r-1", trace("chat.start"), start,
                interaction("i-1", "approval", "Approve?"), gate, *simple())
    host.script("r-2", *simple())

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(d.repl.running)
        d.type("my next thou")
        await asyncio.sleep(0.1)
        start.open()
        await d.until(_asking(d))
        d.type(ENTER)
        await d.until(lambda: len(host.answers) == 1)
        gate.open()
        await d.idle()
        # The draft is back in the input; finish it and send.
        d.type("ght" + ENTER)
        await d.until(lambda: len(host.submitted) == 2)
        await d.idle()

    run(script, host)
    assert host.submitted[1]["message"] == "my next thought"


def test_an_interaction_that_times_out_before_it_is_asked_is_dropped() -> None:
    host = FakeHost()
    host.script(
        "r-1",
        interaction("i-1", "approval", "Approve?"),
        ack("i-1", "deny", timed_out=True),
        *simple("Went on without it."),
    )

    async def script(d: ReplDriver) -> None:
        await d.say("go")

    out = run(script, host).output
    assert "Interaction i-1 timed out" in out
    assert "Went on without it." in out
    assert host.answers == []


def test_an_answer_the_host_refuses_is_reported() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", interaction("i-1", "info", "Name?"), gate, *simple())

    def closed(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise MashHostClientError("interaction 'i-1' is no longer open", status_code=409)

    host.answer_event = closed  # type: ignore[method-assign]

    async def script(d: ReplDriver) -> None:
        d.type("go" + ENTER)
        await d.until(_asking(d))
        d.type("sid" + ENTER)
        await d.until(lambda: "was not accepted" in d.output)
        gate.open()
        await d.idle()

    assert "no longer open" in run(script, host).output


# --- workflow reports ----------------------------------------------------------


def _bar(d: ReplDriver) -> str:
    return "".join(text for _, text in d.repl._toolbar())


def test_a_report_that_comes_while_idle_is_followed_like_a_reply() -> None:
    host = FakeHost()

    async def script(d: ReplDriver) -> None:
        await d.until(lambda: host.watches)
        host.push_report(
            "s-1", "a1", "r-rep", *simple("The TV dropped to $1,499."),
            message="Workflow 'tv-watch' run a1 ended: completed. Output: {\"price\": 1499}",
        )
        await d.until(lambda: "The TV dropped to $1,499." in d.output)
        await d.idle()

    d = run(script, host)
    assert host.watches == [("s-1", 0)]
    assert "● Workflow 'tv-watch' run a1 ended: completed." in d.output
    # The event's output dump isn't shown: the report says what it found.
    assert "1499}" not in d.output
    assert host.submitted == []
    # Nothing of it is taken as the user's message.
    assert d.repl._last_message == ""
    assert d.repl._reports == set()


def test_a_report_waits_for_the_answer_streaming_in_the_foreground() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", gate, *simple("Your answer."))

    async def script(d: ReplDriver) -> None:
        d.type("question" + ENTER)
        await d.until(lambda: d.repl.running())
        host.push_report("s-1", "a1", "r-rep", *simple("Report text."))
        await d.until(lambda: d.repl.queue)
        assert "Report text." not in d.output
        assert d.repl.queue == ["Workflow 'watch' run a1 ended: completed."]
        gate.open()
        await d.until(lambda: "Report text." in d.output)
        await d.idle()

    d = run(script, host)
    out = d.output
    assert out.index("Your answer.") < out.index("● Workflow 'watch' run a1") < out.index(
        "Report text."
    )


def test_a_message_sent_while_a_report_is_written_queues_behind_it() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", *simple("Second answer."))

    async def script(d: ReplDriver) -> None:
        await d.until(lambda: host.watches)
        host.push_report("s-1", "a1", "r-rep", gate, *simple("Report text."))
        await d.until(lambda: d.repl.running())
        d.type("next question" + ENTER)
        await d.until(lambda: d.repl.queue == ["next question"])
        # The queued message is the user's to take back; a report never is.
        gate.open()
        await d.until(lambda: "Second answer." in d.output)
        await d.idle()

    d = run(script, host)
    out = d.output
    assert out.index("Report text.") < out.index("› next question") < out.index("Second answer.")


def test_a_queued_report_cannot_be_taken_back_with_up() -> None:
    host = FakeHost()
    gate = Gate()
    host.script("r-1", gate, *simple("Answer."))

    async def script(d: ReplDriver) -> None:
        d.type("question" + ENTER)
        await d.until(lambda: d.repl.running())
        host.push_report("s-1", "a1", "r-rep", *simple("Report text."))
        await d.until(lambda: d.repl.queue)
        # Up goes to the input's history instead.
        d.type(UP)
        await asyncio.sleep(0.05)
        assert d.repl.queue == ["Workflow 'watch' run a1 ended: completed."]
        d.type(CTRL_C)
        gate.open()
        await d.until(lambda: "Report text." in d.output)
        await d.idle()

    run(script, host)
    assert host.cancelled == []


def test_the_status_bar_counts_running_workflows_and_active_schedules() -> None:
    host = FakeHost()
    host.session_runs = [
        {"run_id": "a1", "status": "running"},
        {"run_id": "a0", "status": "completed"},
        # A scheduled run counts under its schedule.
        {"run_id": "s1-3", "status": "running", "schedule_id": "s1"},
    ]
    host.schedules = [{"schedule_id": "s1", "status": "active"},
                      {"schedule_id": "s0", "status": "ended"}]

    async def script(d: ReplDriver) -> None:
        await d.until(lambda: "1 workflow running" in _bar(d))
        assert "1 schedule active" in _bar(d)
        host.session_runs[0]["status"] = "completed"
        host.push_report("s-1", "a1", "r-rep", *simple("Report text."))
        await d.until(lambda: "workflow running" not in _bar(d))
        assert "1 schedule active" in _bar(d)
        await d.idle()

    run(script, host)


def test_the_manager_turn_reads_the_workflow_count_again() -> None:
    host = FakeHost()
    host.script(
        "r-1",
        {"event": "request.started", "data": {"agent_id": "workflow-manager"}},
        *simple("Started tv-watch."),
    )

    async def script(d: ReplDriver) -> None:
        await d.until(lambda: host.watches)
        host.session_runs = [{"run_id": "a1", "status": "queued"}]
        await d.say("watch the tv price")
        await d.until(lambda: "1 workflow running" in _bar(d))

    d = run(script, host)
    assert d.repl.foreground.routed_agent == "workflow-manager"


def test_a_replayed_report_shows_as_a_report_and_the_stream_goes_on_after_it() -> None:
    host = FakeHost()
    host.past("s-old", "watch the tv", "p-1", *simple("Started."))
    host.past("s-old", "Workflow 'tv-watch' run a1 ended: completed. Output: {}", "p-2",
              *simple("It dropped."))
    host.past_events["s-old"][1]["source"] = "workflow"

    async def script(d: ReplDriver) -> None:
        await d.until(lambda: host.watches)

    d = run(script, host, target={"session_id": "s-old", "resumed": True})
    assert "● Workflow 'tv-watch' run a1 ended: completed." in d.output
    assert "› Workflow" not in d.output
    assert d.repl._last_message == "watch the tv"
    assert host.watches == [("s-old", 2)]


# --- the input box -------------------------------------------------------------


def test_the_input_sits_between_two_rules_over_the_status_bar() -> None:
    host = FakeHost()

    async def script(d: ReplDriver) -> None:
        await asyncio.sleep(0.05)
        message = "".join(text for _, text in d.repl._message())
        assert message.endswith("─\n› ")
        top, status = _bar(d).split("\n")
        assert set(top) == {"─"}
        assert "app-1" in status and "/help" in status

    run(script, host)


def test_an_open_menu_shows_under_the_box_in_place_of_the_status_bar() -> None:
    host = FakeHost()

    async def script(d: ReplDriver) -> None:
        d.type("/he")
        await d.until(lambda: d.repl.input.session.default_buffer.complete_state is not None)
        await d.until(lambda: "Show the commands" in _bar(d))
        assert "app-1" not in _bar(d)
        d.type(CTRL_C)
        await d.until(lambda: "app-1" in _bar(d))

    run(script, host)
