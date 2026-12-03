"""The board: a conversation's final entries, and its one summary.

A conversation's board is the ``memory_turns`` rows of the companion session
in ``seq`` order. Every agent the companion routes to in the conversation
reads the latest summary and every entry after it, each labelled with its
number and author. An entry's ``tokens`` is its size as those agents read
it (``entry_tokens``). When a turn ends with the last entry's
``board_tokens`` at the companion's threshold, the companion writes a summary
entry at the next ``seq``, before the session's next message starts. Entries
before a summary stay readable by number.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from ..core.llm import LLMProvider
from ..core.llm.types import LLMContentBlock, LLMMessage, LLMRequest
from ..logging import bound_session_id, bound_trace_id
from .failed_turns import format_failed_request, is_failed_turn
from .store import BOARD_SUMMARY, WORKFLOW_REPORT, WORKFLOW_RESULT, MemoryStore

BOARD_COMPACTION_PROMPT = """You summarize a conversation board for the agents that read it next.
Each entry is numbered and names the agent that wrote it.

Requirements:
- Keep it concise and factual.
- Say which agent did what, with the entry numbers, so a reader can open an
  entry in full.
- Capture key decisions, results, constraints and open questions.
- Include any user preferences or stated goals.
- Keep names, paths, links and ids the user may come back to exactly.
- Output plain text with these sections:
  Summary:
  Decisions:
  Open Questions:
  User Preferences:
"""


# Board sizes are estimated from text, so every entry is measured the same way
# whatever wrote it: an agent, a workflow run, a failed request or a summary.
CHARS_PER_TOKEN = 4


def entry_tokens(
    *,
    agent_id: str,
    user_message: str,
    agent_response: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> int:
    """An entry's size on the board: its label, message and reply as agents
    read them, at about ``CHARS_PER_TOKEN`` characters per token."""
    text = render_board(
        [
            {
                "seq": 0,
                "agent_id": agent_id,
                "user_message": user_message,
                "agent_response": agent_response,
                "metadata": dict(metadata or {}),
            }
        ]
    )
    return -(-len(text) // CHARS_PER_TOKEN)


def board_label(entry: Dict[str, Any]) -> str:
    """An entry's label: its number, its author, and what it is."""
    meta = entry.get("metadata") or {}
    seq, author = entry.get("seq"), entry.get("agent_id")
    if meta.get("type") == BOARD_SUMMARY:
        return f"[entry {seq} · {author} · summary of the entries before it]"
    tags = []
    if meta.get("type") == WORKFLOW_RESULT:
        tags.append("workflow run")
    if is_workflow_exit(entry):
        tags.append("workflow exit")
    if is_failed_turn(entry):
        tags.append("failed")
    return "[" + " · ".join([f"entry {seq}", str(author), *tags]) + "]"


def is_workflow_exit(entry: Dict[str, Any]) -> bool:
    """Whether the entry answers a workflow run's exit event, not the user."""
    return (entry.get("metadata") or {}).get("source") == "workflow"


def render_board(entries: List[Dict[str, Any]]) -> str:
    """The board as plain text: each entry's label, message and reply."""
    parts: List[str] = []
    for entry in entries:
        meta = entry.get("metadata") or {}
        lines = [board_label(entry)]
        user_text = str(entry.get("user_message") or "")
        if is_failed_turn(entry):
            lines.append(format_failed_request(user_text, meta))
        elif user_text and meta.get("type") != BOARD_SUMMARY:
            speaker = "Workflow" if is_workflow_exit(entry) else "User"
            lines.append(f"{speaker}: {user_text}")
        reply = str(entry.get("agent_response") or "")
        if reply:
            author = "Summary" if meta.get("type") == BOARD_SUMMARY else str(entry.get("agent_id"))
            lines.append(f"{author}: {reply}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def entry_kind(entry: Dict[str, Any]) -> str:
    """``summary``, ``workflow`` (a run started or reported on), ``failed`` or ``turn``."""
    kind = (entry.get("metadata") or {}).get("type")
    if kind == BOARD_SUMMARY:
        return "summary"
    if kind in (WORKFLOW_RESULT, WORKFLOW_REPORT):
        return "workflow"
    if is_failed_turn(entry):
        return "failed"
    return "turn"


def entry_author(entry: Dict[str, Any]) -> str:
    """Who filled the entry: its workflow for a workflow run, which the
    companion writes, else the agent that wrote it."""
    if entry_kind(entry) == "workflow":
        workflow_id = (entry.get("metadata") or {}).get("workflow_id")
        if workflow_id:
            return str(workflow_id)
    return str(entry.get("agent_id") or "")


def board_stats(entries: List[Dict[str, Any]], *, threshold: int) -> Dict[str, Any]:
    """The board's size, headroom, last summary and share by author.

    ``entries`` is the board as ``read_board`` returns it: the latest summary
    and every entry after it. Its last entry's ``board_tokens`` is the sum of
    their ``tokens``, so the author rows add up to it. ``headroom`` is None
    when compaction is off (``threshold`` 0), and below 0 when a turn took the
    board past the threshold and its summary is not written yet.
    """
    board_tokens = int(entries[-1]["board_tokens"]) if entries else 0
    summary = entries[0] if entries and entry_kind(entries[0]) == "summary" else None
    last_summary = None
    if summary is not None:
        meta = summary.get("metadata") or {}
        last_summary = {
            "seq": int(summary["seq"]),
            "created_at": summary.get("created_at"),
            "covers": meta.get("covers"),
            "reason": meta.get("reason"),
            "tokens": int(summary.get("tokens") or 0),
        }
    rows: Dict[tuple[str, str], Dict[str, Any]] = {}
    for entry in entries:
        kind = entry_kind(entry)
        group = "summary" if kind == "summary" else "workflow" if kind == "workflow" else "agent"
        author = "summary" if group == "summary" else entry_author(entry)
        tokens = int(entry.get("tokens") or 0)
        row = rows.setdefault(
            (group, author),
            {"author": author, "kind": group, "entries": 0, "tokens": 0, "largest": 0},
        )
        row["entries"] += 1
        row["tokens"] += tokens
        row["largest"] = max(row["largest"], tokens)
    by_author = sorted(rows.values(), key=lambda row: (-row["tokens"], row["author"]))
    for row in by_author:
        row["share"] = row["tokens"] / board_tokens if board_tokens else 0.0
    return {
        "threshold": int(threshold),
        "board_tokens": board_tokens,
        "headroom": int(threshold) - board_tokens if threshold > 0 else None,
        "last_seq": int(entries[-1]["seq"]) if entries else 0,
        "entries_since_summary": len(entries) - (1 if summary is not None else 0),
        "last_summary": last_summary,
        "by_author": by_author,
    }


async def compact_board(
    store: MemoryStore,
    llm: LLMProvider,
    *,
    session_id: str,
    agent_id: str,
    trace_id: str,
    threshold: int,
    max_tokens: int,
    temperature: float,
    reason: str = "auto",
) -> Optional[Dict[str, Any]]:
    """Write a summary entry when the board has reached ``threshold`` tokens.

    It covers the previous summary and every entry after it, and goes on the
    board at the next ``seq`` with ``agent_id`` as its author. ``reason``
    ``manual`` writes it whatever the size, when the board has entries since
    its last summary. ``trace_id`` is the entry's, so a step that runs again
    stores it once. Returns the summary entry, or None when nothing was written.
    """
    last = await store.last_entry(session_id)
    if last is None or (last.get("metadata") or {}).get("type") == BOARD_SUMMARY:
        return None
    if reason != "manual" and (threshold <= 0 or int(last["board_tokens"]) < threshold):
        return None
    entries = await store.read_board(session_id)
    started = time.monotonic()
    # The model call runs in the summary's own trace; the provider reads both
    # ids from context.
    with bound_trace_id(trace_id), bound_session_id(session_id):
        response = await llm.send(
            LLMRequest(
                model=llm.model,
                system=BOARD_COMPACTION_PROMPT,
                messages=[
                    LLMMessage(
                        role="user",
                        content=[LLMContentBlock.text(render_board(entries))],
                    )
                ],
                tools=[],
                max_tokens=max_tokens,
                temperature=temperature,
                use_prompt_caching=False,
            )
        )
    summary = response.text.strip()
    if not summary:
        raise RuntimeError("the board summary came back empty")
    duration_ms = int((time.monotonic() - started) * 1000)
    first, final = int(entries[0]["seq"]), int(entries[-1]["seq"])
    usage = getattr(response, "usage", None)
    metadata = {
        "type": BOARD_SUMMARY,
        "reason": reason,
        "covers": [first, final],
        # The summary's model call, so its cost and time are on record.
        "model": llm.model,
        "usage": {
            "input": int(getattr(usage, "input_tokens", None) or 0),
            "output": int(getattr(usage, "output_tokens", None) or 0),
        },
        "duration_ms": duration_ms,
    }
    user_message = f"[summary of entries {first}-{final}]"
    await store.append_entry(
        trace_id=trace_id,
        session_id=session_id,
        agent_id=agent_id,
        user_message=user_message,
        agent_response=summary,
        signals={},
        context_tokens=0,
        tokens=entry_tokens(
            agent_id=agent_id,
            user_message=user_message,
            agent_response=summary,
            metadata=metadata,
        ),
        metadata=metadata,
    )
    return await store.last_entry(session_id)


__all__ = [
    "BOARD_COMPACTION_PROMPT",
    "CHARS_PER_TOKEN",
    "board_label",
    "is_workflow_exit",
    "board_stats",
    "compact_board",
    "entry_author",
    "entry_kind",
    "entry_tokens",
    "render_board",
]
