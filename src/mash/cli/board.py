"""A conversation's board: its numbers, its entries, one entry in full."""

from __future__ import annotations

import time
from typing import Any

from .render import fmt_tokens
from .sessions import fmt_ago

# The entries read's page size: the API's largest.
PAGE = 500


def read_entries(
    client: Any, session_id: str, *, after: int = 0, last: int | None = None
) -> list[dict[str, Any]]:
    """The conversation's entries after ``after``, oldest first; with
    ``last``, only the last that many."""
    if last is not None:
        board = client.get_board(session_id)
        end = int(board.get("last_seq") or 0)
        if end <= after or last <= 0:
            return []
        return client.get_board_entries(session_id, before=end + 1, limit=last)
    entries: list[dict[str, Any]] = []
    while True:
        page = client.get_board_entries(session_id, after=after, limit=PAGE)
        entries.extend(page)
        if len(page) < PAGE:
            return entries
        after = int(page[-1]["seq"])


def _percent(share: float) -> str:
    value = share * 100
    return f"{value:.1f}%" if 0 < value < 1 else f"{round(value)}%"


def show_board(renderer: Any, board: dict[str, Any], *, now: float | None = None) -> None:
    """The board's size against the threshold, the last summary and the share
    by author."""
    now = time.time() if now is None else now
    size = int(board.get("board_tokens") or 0)
    threshold = int(board.get("threshold") or 0)
    headroom = board.get("headroom")
    if threshold <= 0 or headroom is None:
        head = f"{fmt_tokens(size)} tokens · compaction is off"
    elif headroom >= 0:
        head = (
            f"{fmt_tokens(size)} / {fmt_tokens(threshold)} tokens · "
            f"{fmt_tokens(headroom)} until the next summary"
        )
    else:
        head = (
            f"{fmt_tokens(size)} / {fmt_tokens(threshold)} tokens · "
            f"{fmt_tokens(-headroom)} over; the summary runs after this turn"
        )
    renderer.section(f"Board  {head}")
    summary = board.get("last_summary")
    if summary:
        covers = summary.get("covers") or []
        span = f"covers {covers[0]}–{covers[1]}" if len(covers) == 2 else ""
        parts = [
            f"entry {summary.get('seq')}",
            fmt_ago(now - float(summary.get("created_at") or 0.0)),
            span,
            str(summary.get("reason") or ""),
            f"{fmt_tokens(int(summary.get('tokens') or 0))} tokens",
        ]
        renderer.muted("Last summary  " + " · ".join(p for p in parts if p))
    else:
        renderer.muted("No summary yet")
    rows = [
        [
            str(row.get("author") or ""),
            str(row.get("kind") or ""),
            str(row.get("entries") or 0),
            fmt_tokens(int(row.get("tokens") or 0)),
            _percent(float(row.get("share") or 0.0)),
            fmt_tokens(int(row.get("largest") or 0)),
        ]
        for row in board.get("by_author") or []
    ]
    if rows:
        renderer.table(
            ["Author", "Kind", "Entries", "Tokens", "Share", "Largest"], rows, numeric=4
        )


def show_entries(renderer: Any, entries: list[dict[str, Any]]) -> None:
    """One line per entry: number, author, kind, tokens added, board size after."""
    if not entries:
        renderer.muted("No entries.")
        return
    renderer.table(
        ["#", "Author", "Kind", "Added", "Total"],
        [
            [
                str(entry.get("seq")),
                str(entry.get("author") or ""),
                str(entry.get("kind") or ""),
                fmt_tokens(int(entry.get("tokens") or 0)),
                fmt_tokens(int(entry.get("board_tokens") or 0)),
            ]
            for entry in entries
        ],
        numeric=2,
    )


def show_entry(renderer: Any, entry: dict[str, Any]) -> None:
    """One entry in full: its label, sizes, message and reply."""
    kind = str(entry.get("kind") or "")
    head = [f"entry {entry.get('seq')}", str(entry.get("author") or ""), kind]
    renderer.section(" · ".join(head))
    renderer.muted(
        f"added {fmt_tokens(int(entry.get('tokens') or 0))} · "
        f"board {fmt_tokens(int(entry.get('board_tokens') or 0))}"
    )
    if kind == "summary":
        covers = entry.get("covers") or []
        if len(covers) == 2:
            renderer.muted(f"covers entries {covers[0]}–{covers[1]} · {entry.get('reason') or ''}")
    elif entry.get("user_message"):
        renderer.info("User")
        renderer.markdown(str(entry["user_message"]))
    if kind == "failed":
        error = entry.get("error") or {}
        renderer.error(str(error.get("error") or error.get("error_code") or "failed"))
    if kind == "cancelled":
        renderer.muted("cancelled before a reply")
    reply = str(entry.get("agent_response") or "")
    if reply:
        renderer.info("Summary" if kind == "summary" else str(entry.get("agent_id") or ""))
        renderer.markdown(reply)
