"""Finished output (rich) and the live area and status bar (prompt_toolkit)."""

from __future__ import annotations

import io
from typing import Any

from rich.console import Console

from mash.cli.render import (
    OutputPrinter,
    RichRenderer,
    clip,
    fmt_seconds,
    fmt_tokens,
    live_rows,
    prompt_style_rules,
    rich_theme,
    status_bar,
    tool_display,
)
from mash.cli.views import RequestView, ToolCall, reduce
from tests.mash.cli.repl_harness import (
    chat_end,
    completed,
    delta,
    interaction,
    tool_end,
    tool_start,
)


def renderer(width: int = 80, **kwargs: Any) -> tuple[RichRenderer, io.StringIO]:
    buffer = io.StringIO()
    console = Console(
        file=buffer, width=width, force_terminal=False, color_system=None,
        theme=rich_theme(), **kwargs,
    )
    return RichRenderer(console), buffer


def printed(*events: dict[str, Any], detail: bool = False, view=None) -> str:
    """What the printer writes for a request's events."""
    out, buffer = renderer(100)
    printer = OutputPrinter(out, detail=lambda: detail)
    view = view or RequestView(agent_id="primary", request_id="r-1", started_at=0.0)
    for event in events:
        for output in reduce(view, event, 10.0):
            printer.print(output, 10.0)
    return buffer.getvalue()


def text_of(fragments: list[tuple[str, str]]) -> str:
    return "".join(text for _, text in fragments)


def test_token_and_time_formats() -> None:
    assert [
        fmt_tokens(n) for n in (0, 950, 4100, 9999, 18_400, 18_600, 999_600, 1_200_000)
    ] == ["0", "950", "4.1k", "10k", "18k", "19k", "1.0M", "1.2M"]
    assert [fmt_seconds(s) for s in (0.84, 9.99, 12.7, 65, 3605)] == [
        "0.8s", "10.0s", "12s", "1m05s", "60m05s",
    ]


def test_clip_keeps_one_line_within_the_width() -> None:
    assert clip("one\n  two   three", 40) == "one two three"
    assert clip("abcdefghij", 6) == "abcde…"
    assert clip("abc", 0) == ""


def test_markdown_has_nothing_drawn_around_it() -> None:
    out, buffer = renderer(60)
    out.markdown("Some **bold** text.")
    assert buffer.getvalue().strip() == "Some bold text."
    out.markdown("   ")
    assert buffer.getvalue().strip() == "Some bold text."


def test_code_blocks_print_without_padding() -> None:
    out, buffer = renderer(60)
    out.markdown("```python\nx = 1\nprint(x)\n```")
    assert buffer.getvalue().splitlines() == ["x = 1", "print(x)"]


def test_markdown_links_are_terminal_hyperlinks(monkeypatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    buffer = io.StringIO()
    console = Console(file=buffer, width=60, force_terminal=True, theme=rich_theme())
    RichRenderer(console).markdown("[the report](https://host/files/report.html)")
    assert "\x1b]8;" in buffer.getvalue()
    assert "https://host/files/report.html" in buffer.getvalue()


def test_blocks_are_set_apart_by_one_blank_line_without_padding() -> None:
    out, buffer = renderer(60)
    out.echo("summarize", "› ", "  ")
    out.markdown("# Summary")
    out.markdown("- one\n- two")
    out.markdown("> a quote")
    out.markdown("| a | b |\n|---|---|\n| 1 | 2 |")
    out.markdown("Done.")
    text = buffer.getvalue()
    assert "\n\n\n" not in text
    assert all(line == line.rstrip() for line in text.splitlines())
    assert text.startswith("› summarize\n\nSummary\n\n • one\n • two\n\n▌ a quote\n\n")
    assert text.endswith("\n\nDone.\n")


def test_tool_lines_after_an_answer_are_set_apart_and_kept_together() -> None:
    out, buffer = renderer(60)
    out.markdown("Looking.")
    out.print("  ✓ one")
    out.print("  ✓ two")
    out.print()
    out.print()
    assert buffer.getvalue() == "Looking.\n\n  ✓ one\n  ✓ two\n\n"


def test_headings_print_on_the_left() -> None:
    out, buffer = renderer(60)
    out.markdown("# Title")
    assert buffer.getvalue() == "Title\n"


def test_a_numbered_list_continues_under_a_new_label() -> None:
    out, buffer = renderer()
    out.markdown("**Private**\n1. fence\n\n**Shared**\n2. chillies\n3. Miami")
    lines = [line.strip() for line in buffer.getvalue().splitlines() if line.strip()]
    assert lines == ["Private", "1 fence", "Shared", "2 chillies", "3 Miami"]


def test_a_year_that_ends_a_sentence_is_not_a_list() -> None:
    out, buffer = renderer()
    out.markdown("We moved in\n1986. It rained.")
    assert buffer.getvalue().strip() == "We moved in 1986. It rained."


def test_the_live_area_draws_markdown_as_it_will_print_without_hyperlinks(monkeypatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    console = Console(file=io.StringIO(), width=60, force_terminal=True, theme=rich_theme())
    live = RichRenderer(console).render_markdown("See [the report](https://host/r.html)", 60)
    assert "the report" in live
    assert "\x1b]8;" not in live


def test_an_answer_prints_in_one_color_with_only_bold_and_italic(monkeypatch) -> None:
    import re

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    console = Console(
        file=io.StringIO(), width=80, force_terminal=True, color_system="256", theme=rich_theme()
    )
    answer = (
        "# Fix\n\n> note\n\n- run `pytest -q` and see [docs](https://host/d) for **why**"
        " and *how*\n\n1. one\n\n```python\ndef add(a: int) -> int:\n    return a  # 42\n```\n"
    )
    live = RichRenderer(console).render_markdown(answer, 80)
    # Bold (1), italic (3), underline (4) and resets only: no foreground,
    # background or dim codes from syntax highlighting or the theme.
    styles = set(re.findall(r"\x1b\[([0-9;]*)m", live))
    assert styles <= {"0", "1", "3", "4", "1;4", "3;4", "1;3"}, styles
    assert "def add(a: int) -> int:" in live


def test_a_table_wraps_its_last_column_instead_of_clipping_it() -> None:
    out, buffer = renderer(50)
    sentence = "Run code in the user's sandbox and see everything it prints."
    out.table(["Tool", "Does"], [["run_code", sentence]])
    text = " ".join(buffer.getvalue().split())
    assert sentence in text
    assert "…" not in text


def test_link_stays_on_one_line_past_console_width() -> None:
    out, buffer = renderer(40)
    url = "http://127.0.0.1:8000/browser/s/" + "t" * 80 + "/vnc.html?autoconnect=1"
    out.link(f"  Open: {url}")
    lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
    assert lines == [f"  Open: {url}"]


def test_a_table_prints_its_headers_and_rows() -> None:
    out, buffer = renderer(60)
    out.table(["Agent", "Name"], [["energy", "Energy"], ["review", "Review"]])
    text = buffer.getvalue()
    assert "Agent" in text and "energy" in text and "Review" in text


def test_tool_display_uses_the_stamped_preview_or_the_default() -> None:
    call = ToolCall("t1", "search", {"query": "pge march"}, started_at=0.0)
    assert tool_display(call) == "search(query=pge march)"
    stamped = ToolCall("t2", "run_code", {"code": "ls"}, 0.0, preview="$ ls")
    assert tool_display(stamped) == "$ ls"


def test_default_level_prints_one_line_per_tool_and_the_answer() -> None:
    text = printed(
        chat_end("tool_call", tool_calls=[{"id": "t1", "name": "search", "arguments": {"q": "x"}}],
                 input_tokens=1200, output_tokens=40),
        tool_start("t1", "search", {"q": "x"}),
        tool_end("t1", "search", content="3 rows", duration_ms=1500),
        delta("The answer.\n\n"),
        chat_end("response", text="The answer."),
    )
    assert text.splitlines()[0] == "  ✓ search(q=x) 1.5s"
    assert "The answer." in text
    assert "step" not in text and "1.2k" not in text and "3 rows" not in text


def test_a_fast_tool_shows_no_duration() -> None:
    text = printed(tool_start("t1", "search"), tool_end("t1", "search", duration_ms=40))
    assert text == "  ✓ search\n"


def test_a_failed_tool_shows_the_last_line_of_a_traceback() -> None:
    traceback = 'Traceback (most recent call last):\n  File "x.py", line 1\nValueError: boom\n'
    text = printed(
        tool_start("t1", "run_code", {"language": "python", "code": "x"}, preview="python: x"),
        tool_end("t1", "run_code", content=traceback, is_error=True),
    )
    assert text.splitlines() == ["  ✗ python: x", "    ValueError: boom"]


def test_long_code_lines_fold_instead_of_being_cropped() -> None:
    out, buffer = renderer(30)
    line = "value = compute(first_argument, second_argument)"
    out.markdown(f"```python\n{line}\n```")
    assert "".join(buffer.getvalue().split("\n")) == line


def test_a_failed_tool_shows_the_first_line_of_its_error() -> None:
    text = printed(
        tool_start("t1", "run_code", {"language": "python", "code": "x"}, preview="python: x"),
        tool_end("t1", "run_code", content="\nNameError: name 'x' is not defined\n  File ...", is_error=True),
    )
    assert text.splitlines() == [
        "  ✗ python: x",
        "    NameError: name 'x' is not defined",
    ]


def test_detail_level_adds_steps_tokens_thinking_and_results() -> None:
    text = printed(
        chat_end(
            "tool_call",
            tool_calls=[{"id": "t1", "name": "search", "arguments": {}}],
            blocks=[{"type": "thinking", "thinking": "I should search."}],
            input_tokens=1200, output_tokens=40, reasoning=64, duration_ms=812,
        ),
        tool_start("t1", "search"),
        tool_end("t1", "search", content="3 rows"),
        detail=True,
    )
    lines = text.splitlines()
    assert lines[0] == "  step 1 · search · 1.2k in / 40 out / 64 reasoning · 0.8s"
    assert lines[1].strip() == "I should search."
    assert lines[2] == "  ✓ search"
    assert lines[3] == "    3 rows"


def test_reasoning_tokens_are_omitted_when_the_provider_reports_none() -> None:
    text = printed(chat_end("response", input_tokens=10, output_tokens=5), detail=True)
    assert "reasoning" not in text


def test_text_before_tool_calls_that_did_not_stream_is_printed() -> None:
    text = printed(
        chat_end("tool_call", text="Let me look.",
                 tool_calls=[{"id": "t1", "name": "search", "arguments": {}}])
    )
    assert text.strip() == "Let me look."


def test_summary_prints_only_at_the_detail_level() -> None:
    view = RequestView(agent_id="primary", request_id="r-1", started_at=0.0)
    reduce(view, chat_end("tool_call", tool_calls=[{"id": "x", "name": "run_code", "arguments": {}}],
                          input_tokens=1000, output_tokens=40), 1.0)
    reduce(view, tool_start("x", "run_code"), 1.0)
    reduce(view, tool_end("x", "run_code"), 2.0)
    reduce(view, chat_end("response", input_tokens=100, output_tokens=10), 3.0)
    reduce(view, completed("ok"), 8.2)

    out, buffer = renderer(100)
    OutputPrinter(out).summary(view, 8.2)
    assert buffer.getvalue() == ""
    OutputPrinter(out, detail=lambda: True).summary(view, 8.2)
    assert buffer.getvalue().strip() == "2 steps · 1 tool · 1.1k tokens · 8.2s"


def test_live_rows_are_empty_when_nothing_runs() -> None:
    assert live_rows(None, 0.0, 80) == []
    done = RequestView(agent_id="primary", request_id="r-1", started_at=0.0)
    reduce(done, completed("x"), 1.0)
    assert live_rows(done, 2.0, 80) == []


def test_the_live_row_shows_what_the_request_is_doing() -> None:
    view = RequestView(agent_id="primary", request_id="r-1", started_at=0.0)
    assert "starting" in text_of(live_rows(view, 3.0, 80))
    reduce(view, chat_end("tool_call", tool_calls=[{"id": "t", "name": "s", "arguments": {}}],
                          input_tokens=4000, output_tokens=100), 1.0)
    reduce(view, tool_start("t1", "search", {"query": "pge"}), 1.0)
    row = text_of(live_rows(view, 12.0, 80))
    assert "search(query=pge)" in row
    assert row.rstrip().endswith("12s · 4.1k")
    reduce(view, tool_end("t1", "search"), 13.0)
    assert "thinking" in text_of(live_rows(view, 13.0, 80))
    reduce(view, delta("Partial answer so far"), 14.0)
    rows = text_of(live_rows(view, 14.0, 80))
    # The streamed text itself is drawn by the REPL, above the rows.
    assert "answering" in rows and "Partial answer so far" not in rows
    reduce(view, interaction("i-1", "approval", "Approve?"), 15.0)
    assert "waiting on you" in text_of(live_rows(view, 15.0, 80))


def test_live_rows_fit_a_narrow_terminal() -> None:
    view = RequestView(agent_id="primary", request_id="r-1", started_at=0.0)
    reduce(view, tool_start("x", "search", {"query": "a very long query " * 10}), 1.0)
    lines = text_of(live_rows(view, 2.0, 40)).splitlines()
    assert lines and all(len(line) <= 40 for line in lines)


def test_queued_messages_are_listed_under_the_request() -> None:
    view = RequestView(agent_id="primary", request_id="r-1", started_at=0.0)
    rows = text_of(live_rows(view, 1.0, 80, queued=["and then this", "also that"]))
    assert rows.splitlines()[1:] == ["  queued: and then this", "  queued: also that"]


def test_the_live_row_uses_the_calls_preview() -> None:
    view = RequestView(agent_id="primary", request_id="r-1", started_at=0.0)
    reduce(view, tool_start("t1", "search", {"query": "pge"}, preview="Looking up bills"), 1.0)
    rows = text_of(live_rows(view, 2.0, 80))
    assert "Looking up bills" in rows


def test_the_status_bar_keeps_the_parts_that_fit() -> None:
    assert text_of(status_bar(["fudge", "", "1 bg", "/help"], 80)) == " fudge · 1 bg · /help"
    assert text_of(status_bar(["fudge", "ctrl-c to cancel", "ctrl-z to background"], 30)) == (
        " fudge · ctrl-c to cancel"
    )


def test_a_theme_overrides_the_palette_in_both_libraries() -> None:
    rules = prompt_style_rules({"accent": "magenta"})
    assert rules["prompt"] == "bold magenta"
    assert rules["live.spinner"] == "magenta"
    assert rules["live.muted"] == ""
    assert rich_theme({"accent": "magenta"}).styles["accent"].color.name == "magenta"


def _table(width: int) -> list[str]:
    out, buffer = renderer(width)
    out.table(
        ["Agent", "Model", "Runs", "In", "Out"],
        [["companion", "claude-haiku-4-5", "2", "33k", "1.3k"],
         ["↳ research", "claude-sonnet-4-6", "3", "111k", "8.9k"]],
        numeric=3,
        footer=["Total", "", "5", "144k", "10k"],
    )
    return [line.rstrip() for line in buffer.getvalue().splitlines()]


def test_numeric_table_right_aligns_and_totals() -> None:
    lines = _table(80)
    assert lines[2].split() == ["companion", "claude-haiku-4-5", "2", "33k", "1.3k"]
    assert set(lines[4].strip()) == {"─"}
    assert lines[5].split() == ["Total", "5", "144k", "10k"]
    # Numbers line up on the right.
    assert lines[2].endswith(" 1.3k") and lines[3].endswith(" 8.9k")


def test_narrow_numeric_table_keeps_its_numbers_and_drops_the_model() -> None:
    lines = _table(36)
    assert lines[0].split() == ["Agent", "Runs", "In", "Out"]
    assert lines[3].split() == ["↳", "research", "3", "111k", "8.9k"]
    assert all("…" not in line for line in lines)


def test_the_agent_the_companion_routed_to_is_named() -> None:
    view = RequestView(agent_id="companion", request_id="r-1", started_at=0.0)
    text = printed(
        {"event": "request.accepted", "data": {"agent_id": "companion"}},
        {"event": "request.accepted", "data": {"agent_id": "inbox"}},
        tool_start("t1", "search", {"q": "x"}),
        tool_end("t1", "search", content="3 rows"),
        view=view,
    )
    assert text.splitlines()[0] == "  → inbox"
    reduce(view, tool_start("t2", "get_thread", {"id": "a"}), 11.0)
    assert "inbox · get_thread(id=a)" in text_of(live_rows(view, 12.0, 80))
