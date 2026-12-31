"""Remote HTTP client for Mash host deployments.

Request/response calls are synchronous on ``httpx.Client``; the REPL runs them
in worker threads. Event streams are async generators on ``httpx.AsyncClient``
that the REPL's tasks read, and that continue from the last event's seq when
the connection drops.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Iterator, Optional, Sequence
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import httpx

from mash.runtime.structured_output import serialize_structured_output

DEFAULT_REQUEST_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
# No read timeout: a stream is quiet while the request waits on the user.
DEFAULT_STREAM_TIMEOUT = httpx.Timeout(10.0, read=None)
# Compacting a session is a model call.
COMPACT_TIMEOUT = httpx.Timeout(180.0, connect=10.0)
# A browser call may start the policy's browser container first.
BROWSER_TIMEOUT = httpx.Timeout(90.0, connect=10.0)

TERMINAL_EVENTS = frozenset(
    {"request.completed", "request.error", "request.cancelled", "event.cancelled"}
)

# A dropped event stream is retried this many times, waiting
# STREAM_RETRY_DELAY * 2**attempt seconds (capped) before each try. Any event
# that arrives resets the count.
STREAM_RETRIES = 5
STREAM_RETRY_DELAY = 0.5
STREAM_RETRY_MAX_DELAY = 8.0


class MashHostClientError(RuntimeError):
    """Raised when Mash host operations fail.

    ``status_code`` is the HTTP status, or None when the host was not reached.
    ``code`` is the API's error code, such as ``CORTEX_NOT_FOUND``, when the
    response carried one.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class _SSEParser:
    """Turns the lines of an SSE body into ``{"event", "data", "seq"?}`` dicts."""

    def __init__(self) -> None:
        self._event: Optional[str] = None
        self._seq: Optional[int] = None
        self._data: list[str] = []

    def feed(self, line: str) -> Optional[dict[str, Any]]:
        """Take one line; return the event it completes, if any."""
        stripped = line.strip()
        if not stripped:
            return self.flush()
        if stripped.startswith(":"):
            return None
        if stripped.startswith("id:"):
            raw = stripped[3:].strip()
            self._seq = int(raw) if raw.isdigit() else None
        elif stripped.startswith("event:"):
            self._event = stripped[6:].strip()
        elif stripped.startswith("data:"):
            self._data.append(stripped[5:].strip())
        return None

    def flush(self) -> Optional[dict[str, Any]]:
        """The buffered event, if it is complete; the buffer is cleared.

        Also called when the body ends: the server sends the terminal event
        as its last frame and closes, and a line reader may drop the blank
        line that ends that frame.
        """
        event_name, data_lines, seq = self._event, self._data, self._seq
        self._event, self._data, self._seq = None, [], None
        if not (event_name and data_lines):
            return None
        raw = "\n".join(data_lines)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        event: dict[str, Any] = {"event": event_name, "data": payload}
        if seq is not None:
            event["seq"] = seq
        return event


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    message = (
        payload.get("error", {}).get("message") if isinstance(payload, dict) else None
    )
    return message or response.text


def _error_code(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return str(code) if code else None


class MashHostClient:
    """Thin client for interacting with a Mash host deployment."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        transport: httpx.BaseTransport | None = None,
        async_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = self._normalize_base_url(base_url)
        self._api_key = api_key
        self._headers = {"Accept": "application/json, text/event-stream"}
        if api_key:
            self._headers["Authorization"] = f"Bearer {api_key}"
        # Tests pass transports; httpx picks its own otherwise.
        self._async_transport = async_transport
        self._session = httpx.Client(
            headers=self._headers,
            timeout=DEFAULT_REQUEST_TIMEOUT,
            transport=transport,
        )

    @staticmethod
    def _normalize_base_url(base_url: str) -> str:
        parts = urlsplit((base_url or "").strip())
        path = parts.path.rstrip("/")
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    @staticmethod
    def _raise_for_status(method: str, path: str, response: httpx.Response) -> None:
        if response.status_code >= 400:
            raise MashHostClientError(
                f"{method} {path} failed ({response.status_code}): "
                f"{_error_message(response)}",
                status_code=response.status_code,
                code=_error_code(response),
            )

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: httpx.Timeout | float | None = None,
    ) -> httpx.Response:
        try:
            response = self._session.request(
                method,
                self._url(path),
                params=query or None,
                json=json_body,
                timeout=timeout if timeout is not None else DEFAULT_REQUEST_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            raise MashHostClientError(f"{method} {path} failed: {exc}") from exc
        self._raise_for_status(method, path, response)
        return response

    def _stream(
        self, path: str, *, query: dict[str, Any] | None = None
    ) -> Iterator[dict[str, Any]]:
        """Read one SSE response to its end, on the calling thread."""
        parser = _SSEParser()
        try:
            with self._session.stream(
                "GET",
                self._url(path),
                params=query or None,
                timeout=DEFAULT_STREAM_TIMEOUT,
            ) as response:
                if response.status_code >= 400:
                    response.read()
                self._raise_for_status("GET", path, response)
                for line in response.iter_lines():
                    event = parser.feed(line)
                    if event is not None:
                        yield event
        except httpx.HTTPError as exc:
            raise MashHostClientError(f"GET {path} failed: {exc}") from exc
        event = parser.flush()
        if event is not None:
            yield event

    async def _astream(
        self, path: str, *, query: dict[str, Any] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Read one SSE response to its end, on the event loop.

        Transport errors are raised as ``httpx.HTTPError`` for the caller to
        retry; an error status is a ``MashHostClientError``.
        """
        parser = _SSEParser()
        # One client per stream: streams are few and long, and a client is
        # bound to the loop that opened it.
        async with httpx.AsyncClient(
            headers=self._headers,
            timeout=DEFAULT_STREAM_TIMEOUT,
            transport=self._async_transport,
        ) as session:
            async with session.stream(
                "GET", self._url(path), params=query or None
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                self._raise_for_status("GET", path, response)
                async for line in response.aiter_lines():
                    event = parser.feed(line)
                    if event is not None:
                        yield event
        event = parser.flush()
        if event is not None:
            yield event

    def health(self) -> dict[str, Any]:
        response = self._request("GET", "/api/v1/health")
        return response.json()["data"]

    def list_agents(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/api/v1/agent")
        payload = response.json()["data"]
        agents = payload.get("agents")
        if not isinstance(agents, list):
            return []
        return [agent for agent in agents if isinstance(agent, dict)]

    def get_agent(self, agent_id: str) -> dict[str, Any]:
        response = self._request("GET", f"/api/v1/agent/{quote(agent_id, safe='')}")
        return response.json()["data"]

    def get_host(self) -> dict[str, Any]:
        """The host's member agents, with their metadata, and its workflows."""
        response = self._request("GET", "/api/v1/host")
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def put_policy(self, policy_id: str, policy: dict[str, Any]) -> dict[str, Any]:
        """Create the policy, or replace the whole of an existing one."""
        response = self._request(
            "PUT", f"/api/v1/policies/{quote(policy_id, safe='')}", json_body=policy
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def get_policy(self, policy_id: str) -> dict[str, Any]:
        response = self._request("GET", f"/api/v1/policies/{quote(policy_id, safe='')}")
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def delete_policy(self, policy_id: str) -> dict[str, Any]:
        """Delete the policy with its sandbox and browser profile."""
        response = self._request(
            "DELETE", f"/api/v1/policies/{quote(policy_id, safe='')}", timeout=BROWSER_TIMEOUT
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    # --- sandboxes ----------------------------------------------------------

    def list_sandboxes(self) -> list[dict[str, Any]]:
        """This deployment's sandboxes, running or stopped."""
        response = self._request("GET", "/api/v1/sandboxes")
        data = response.json()["data"]
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def stop_sandbox(self, policy_id: str) -> dict[str, Any]:
        """Stop the policy's sandbox, keeping its files."""
        response = self._request(
            "POST",
            f"/api/v1/sandboxes/{quote(policy_id, safe='')}/stop",
            timeout=BROWSER_TIMEOUT,
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def sandbox_shell_url(self, policy_id: str, query: dict[str, str]) -> tuple[str, dict[str, str]]:
        """The websocket URL of a shell in the policy's sandbox, and its headers."""
        base = self.base_url
        if base.startswith("https://"):
            base = "wss://" + base[len("https://"):]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://"):]
        url = f"{base}/api/v1/sandboxes/{quote(policy_id, safe='')}/shell?{urlencode(query)}"
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        return url, headers

    # --- events -------------------------------------------------------------

    @staticmethod
    def _events_path(session_id: str, *parts: str) -> str:
        path = f"/api/v1/sessions/{quote(session_id, safe='')}/events"
        return path + "".join(f"/{quote(part, safe='')}" for part in parts)

    def post_event(
        self,
        session_id: str,
        *,
        event_id: str,
        app_id: str,
        policy_id: str,
        message: str,
        structured_output: Any = None,
        agent_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Post a new event; its state, with the ``request_id`` it runs as.

        ``agent_id`` names the host's agent the companion routes it to,
        without classifying it. ``metadata`` goes with the event, for the
        deployment and the agent's tools; it is not part of the message.
        """
        json_body: dict[str, Any] = {
            "event_id": event_id,
            "app_id": app_id,
            "policy_id": policy_id,
            "message": message,
        }
        if structured_output is not None:
            json_body["structured_output"] = serialize_structured_output(structured_output)
        if agent_id is not None:
            json_body["agent_id"] = agent_id
        if metadata is not None:
            json_body["metadata"] = metadata
        response = self._request("POST", self._events_path(session_id), json_body=json_body)
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def answer_event(
        self, session_id: str, event_id: str, *, interaction_id: str, response: Any
    ) -> dict[str, Any]:
        """Answer an open interaction of the event's request."""
        resp = self._request(
            "POST",
            self._events_path(session_id),
            json_body={"event_id": event_id, "interaction_id": interaction_id, "response": response},
        )
        data = resp.json()["data"]
        return data if isinstance(data, dict) else {}

    def cancel_event(self, session_id: str, event_id: str) -> dict[str, Any]:
        response = self._request("POST", self._events_path(session_id, event_id, "cancel"))
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def list_events(
        self, session_id: str, *, after_seq: int = 0, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """The session's events in ``seq`` order, after ``after_seq``."""
        query: dict[str, Any] = {"after_seq": after_seq}
        if limit is not None:
            query["limit"] = limit
        response = self._request("GET", self._events_path(session_id), query=query)
        events = response.json()["data"].get("events")
        if not isinstance(events, list):
            return []
        return [event for event in events if isinstance(event, dict)]

    def get_event(self, session_id: str, event_id: str) -> dict[str, Any]:
        response = self._request("GET", self._events_path(session_id, event_id))
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def handoff_link(
        self, session_id: str, event_id: str, interaction_id: str
    ) -> dict[str, Any]:
        """A new live-view link for an open browser interaction: ``{url, expires_at}``."""
        response = self._request(
            "POST",
            self._events_path(session_id, event_id, "interactions", interaction_id, "handoff"),
            timeout=BROWSER_TIMEOUT,
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    async def event_events(
        self, session_id: str, event_id: str, *, after: int = 0
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield the event's frames: ``event.queued`` while it waits, then its request's.

        It ends at the request's end frame, or at ``event.cancelled`` for an
        event cancelled while queued, and reconnects as ``request_events``
        does.
        """
        async for event in self._follow(
            self._events_path(session_id, event_id, "stream"), after=after, unsequenced_ok=True
        ):
            yield event

    async def session_events(
        self, session_id: str, *, after_seq: int = 0
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield the session's new events as they are posted, for as long as it is read.

        Each is the event as ``list_events`` reports it, as it was when posted.
        A dropped connection is opened again after the last seq seen, waiting
        longer each time up to ``STREAM_RETRY_MAX_DELAY``; an error status
        raises ``MashHostClientError``.
        """
        cursor = max(0, int(after_seq))
        failures = 0
        while True:
            try:
                async for frame in self._astream(
                    "/api/v1/events/stream",
                    query={"session_id": session_id, "after_seq": cursor},
                ):
                    failures = 0
                    record = frame.get("data")
                    if frame.get("event") != "event.posted" or not isinstance(record, dict):
                        continue
                    seq = record.get("seq")
                    if isinstance(seq, int):
                        cursor = max(cursor, seq)
                    yield record
            except httpx.HTTPError:
                pass
            failures = min(failures + 1, 8)
            await asyncio.sleep(
                min(STREAM_RETRY_DELAY * 2 ** (failures - 1), STREAM_RETRY_MAX_DELAY)
            )

    def compact_session(self, agent_id: str, session_id: str) -> dict[str, Any]:
        """Summarize the session's history; returns ``summary_text`` and ``trace_id``."""
        response = self._request(
            "POST",
            f"/api/v1/agent/{quote(agent_id, safe='')}/sessions/{quote(session_id, safe='')}/compact",
            json_body={"reason": "manual"},
            # The summary is a model call.
            timeout=COMPACT_TIMEOUT,
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def list_tools(self) -> list[dict[str, Any]]:
        """The host's tools, each as ``{"tool", "agents"}``."""
        tools = self._request("GET", "/api/v1/tools").json()["data"].get("tools")
        return tools if isinstance(tools, list) else []

    def list_skills(self) -> list[dict[str, Any]]:
        """The host's skills, each as ``{"skill", "agents"}``."""
        skills = self._request("GET", "/api/v1/skills").json()["data"].get("skills")
        return skills if isinstance(skills, list) else []

    # --- Cortex -------------------------------------------------------------

    @staticmethod
    def _cortex_path(app_id: str, *parts: str) -> str:
        path = f"/api/v1/cortex/apps/{quote(app_id, safe='')}"
        return path + "".join(f"/{quote(part, safe='')}" for part in parts)

    def get_cortex_app(self, app_id: str) -> dict[str, Any]:
        """The app's Cortex: ``profile``, ``version`` and ``entry_count``."""
        data = self._request("GET", self._cortex_path(app_id)).json()["data"]
        return data if isinstance(data, dict) else {}

    def list_cortex_entries(
        self, app_id: str, *, q: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"limit": limit}
        if q:
            query["q"] = q
        response = self._request(
            "GET", self._cortex_path(app_id, "entries"), query=query
        )
        entries = response.json()["data"].get("entries")
        return entries if isinstance(entries, list) else []

    def create_cortex_entry(
        self, app_id: str, *, topic: str, content: str
    ) -> dict[str, Any]:
        response = self._request(
            "POST",
            self._cortex_path(app_id, "entries"),
            json_body={"topic": topic, "content": content},
        )
        entry = response.json()["data"].get("entry")
        return entry if isinstance(entry, dict) else {}

    def delete_cortex_entry(self, app_id: str, entry_id: str) -> None:
        self._request("DELETE", self._cortex_path(app_id, "entries", entry_id))

    # --- browser ------------------------------------------------------------

    def list_browser_sites(self, policy_id: str) -> list[dict[str, Any]]:
        """The sites the policy's browser profile holds cookies for."""
        response = self._request(
            "GET",
            f"/api/v1/browser/policies/{quote(policy_id, safe='')}/sites",
            timeout=BROWSER_TIMEOUT,
        )
        sites = response.json()["data"].get("sites")
        return sites if isinstance(sites, list) else []

    def clear_browser_site(self, policy_id: str, domain: str) -> dict[str, Any]:
        """Sign the policy's browser out of ``domain``."""
        response = self._request(
            "DELETE",
            f"/api/v1/browser/policies/{quote(policy_id, safe='')}/sites/{quote(domain, safe='')}",
            timeout=BROWSER_TIMEOUT,
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def list_session_requests(
        self,
        agent_id: str,
        session_id: str,
        *,
        status: str | None = None,
        started_by: str | None = None,
    ) -> list[dict[str, Any]]:
        query = {
            key: value
            for key, value in (
                ("status", status),
                ("started_by", started_by),
            )
            if value is not None
        }
        response = self._request(
            "GET",
            f"/api/v1/agent/{quote(agent_id, safe='')}/sessions/{quote(session_id, safe='')}/requests",
            query=query or None,
        )
        requests_ = response.json()["data"].get("requests")
        if not isinstance(requests_, list):
            return []
        return [item for item in requests_ if isinstance(item, dict)]

    def get_request_status(self, agent_id: str, request_id: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/api/v1/agent/{quote(agent_id, safe='')}/request/{quote(request_id, safe='')}/status",
        )
        return response.json()["data"]

    def stream_request(
        self, agent_id: str, request_id: str, *, after: int = 0
    ) -> Iterator[dict[str, Any]]:
        """The request's events after seq ``after``, read on the calling thread."""
        yield from self._stream(
            self._request_events_path(agent_id, request_id),
            query={"after": after} if after else None,
        )

    @staticmethod
    def _request_events_path(agent_id: str, request_id: str) -> str:
        return (
            f"/api/v1/agent/{quote(agent_id, safe='')}"
            f"/request/{quote(request_id, safe='')}/events"
        )

    async def request_events(
        self, agent_id: str, request_id: str, *, after: int = 0
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield the request's events after seq ``after`` until its terminal event.

        When the connection drops, or the stream ends before a terminal
        event, it is opened again after the last seq seen, so no event is
        repeated or lost. It gives up with ``MashHostClientError`` after
        ``STREAM_RETRIES`` tries in a row without an event. A host that sends
        no seq cannot be continued: the generator ends where the stream did.
        """
        async for event in self._follow(
            self._request_events_path(agent_id, request_id), after=after
        ):
            yield event

    async def _follow(
        self, path: str, *, after: int, unsequenced_ok: bool = False
    ) -> AsyncIterator[dict[str, Any]]:
        """Read a stream of request frames to its end, reconnecting after its last seq.

        ``unsequenced_ok``: frames without a seq (an event's own) do not stop
        a reconnect.
        """
        cursor = max(0, int(after))
        failures = 0
        while True:
            resumable = True
            error: Exception | None = None
            try:
                async for event in self._astream(
                    path, query={"after": cursor} if cursor else None
                ):
                    failures = 0
                    seq = event.get("seq")
                    if isinstance(seq, int):
                        cursor = seq
                    elif not unsequenced_ok:
                        resumable = False
                    yield event
                    if event.get("event") in TERMINAL_EVENTS:
                        return
            except httpx.HTTPError as exc:
                error = exc
            if not resumable:
                if error is not None:
                    raise MashHostClientError(f"GET {path} failed: {error}") from error
                return
            failures += 1
            if failures > STREAM_RETRIES:
                reason = error or "the stream ended before the request did"
                raise MashHostClientError(
                    f"GET {path} failed: {reason}"
                ) from error
            await asyncio.sleep(
                min(STREAM_RETRY_DELAY * 2 ** (failures - 1), STREAM_RETRY_MAX_DELAY)
            )

    def list_sessions(
        self,
        agent_id: str,
        *,
        app_id: str | None = None,
        limit: int | None = None,
        session_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """The agent's sessions, most recently active first; the app's with
        ``app_id``, and only those named with ``session_ids``."""
        path = f"/api/v1/agent/{quote(agent_id, safe='')}/sessions"
        if session_ids is not None:
            body: dict[str, Any] = {"session_ids": list(session_ids)}
            if app_id is not None:
                body["app_id"] = app_id
            if limit is not None:
                body["limit"] = limit
            response = self._request("POST", f"{path}/lookup", json_body=body)
        else:
            query = {
                key: value
                for key, value in (("app_id", app_id), ("limit", limit))
                if value is not None
            }
            response = self._request("GET", path, query=query or None)
        sessions = response.json()["data"].get("sessions")
        if not isinstance(sessions, list):
            return []
        return [session for session in sessions if isinstance(session, dict)]

    def get_session(self, agent_id: str, session_id: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/api/v1/agent/{quote(agent_id, safe='')}/sessions/{quote(session_id, safe='')}",
        )
        return response.json()["data"]

    def get_history(
        self, agent_id: str, session_id: str, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        query = {"limit": limit} if limit is not None else None
        response = self._request(
            "GET",
            f"/api/v1/agent/{quote(agent_id, safe='')}/sessions/{quote(session_id, safe='')}/history",
            query=query,
        )
        turns = response.json()["data"].get("turns")
        if not isinstance(turns, list):
            return []
        return [turn for turn in turns if isinstance(turn, dict)]

    def get_board(self, session_id: str) -> dict[str, Any]:
        """The conversation's board in numbers: size, headroom, last summary,
        share by author."""
        response = self._request(
            "GET", f"/api/v1/sessions/{quote(session_id, safe='')}/board"
        )
        return response.json()["data"]

    def get_board_entries(
        self,
        session_id: str,
        *,
        after: int | None = None,
        before: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """The conversation's entries with ``after < seq < before``, in full."""
        query = {
            key: value
            for key, value in (("after", after), ("before", before), ("limit", limit))
            if value is not None
        }
        response = self._request(
            "GET",
            f"/api/v1/sessions/{quote(session_id, safe='')}/board/entries",
            query=query or None,
        )
        entries = response.json()["data"].get("entries")
        if not isinstance(entries, list):
            return []
        return [entry for entry in entries if isinstance(entry, dict)]

    def get_reasoning_trace(
        self,
        agent_id: str,
        session_id: str,
        trace_id: str,
    ) -> dict[str, Any]:
        response = self._request(
            "GET",
            (
                f"/api/v1/agent/{quote(agent_id, safe='')}"
                f"/session/{quote(session_id, safe='')}"
                f"/trace/{quote(trace_id, safe='')}/reasoning"
            ),
        )
        return response.json()["data"]

    def list_traces(
        self,
        agent_id: str,
        session_id: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        response = self._request(
            "GET",
            "/api/v1/telemetry/traces",
            query={"agent_id": agent_id, "session_id": session_id, "limit": limit},
        )
        traces = response.json()["data"].get("traces")
        if not isinstance(traces, list):
            return []
        return traces

    def list_messages(self, session_id: str, limit: int = 5) -> list[dict[str, Any]]:
        """The session's latest messages, newest first, each with its requests."""
        response = self._request(
            "GET",
            "/api/v1/telemetry/messages",
            query={"session_id": session_id, "limit": limit},
        )
        messages = response.json()["data"].get("messages")
        return messages if isinstance(messages, list) else []

    def get_trace_analysis(
        self,
        agent_id: str,
        session_id: str,
        trace_id: str,
    ) -> dict[str, Any]:
        response = self._request(
            "GET",
            "/api/v1/telemetry/trace/analysis",
            query={"agent_id": agent_id, "session_id": session_id, "trace_id": trace_id},
        )
        return response.json()["data"]

    def submit_feedback(
        self,
        agent_id: str,
        *,
        message: str,
        feedback_type: str = "text",
        session_id: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "agent_id": agent_id,
            "message": message,
            "feedback_type": feedback_type,
        }
        if session_id is not None:
            body["session_id"] = session_id
        if request_id is not None:
            body["request_id"] = request_id
        if trace_id is not None:
            body["trace_id"] = trace_id
        if context is not None:
            body["context"] = context
        response = self._request("POST", "/api/v1/feedback", json_body=body)
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def record_command_event(self, event: dict[str, Any]) -> None:
        """Ship one CLI command lifecycle event to the host (best-effort)."""
        body = {k: v for k, v in event.items() if v is not None}
        self._request(
            "POST",
            "/api/v1/telemetry/command-events",
            json_body=body,
            timeout=5.0,
        )

    def list_feedback(
        self,
        agent_id: str,
        *,
        after: float,
        before: float | None = None,
        session_id: str | None = None,
        feedback_type: str | None = None,
        q: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"agent_id": agent_id, "after": after}
        if before is not None:
            query["before"] = before
        if session_id is not None:
            query["session_id"] = session_id
        if feedback_type is not None:
            query["feedback_type"] = feedback_type
        if q is not None:
            query["q"] = q
        if limit is not None:
            query["limit"] = limit
        response = self._request("GET", "/api/v1/feedback", query=query)
        feedback = response.json()["data"].get("feedback")
        if not isinstance(feedback, list):
            return []
        return [item for item in feedback if isinstance(item, dict)]

    def list_workflows(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/api/v1/workflow")
        workflows = response.json()["data"].get("workflows")
        if not isinstance(workflows, list):
            return []
        return [workflow for workflow in workflows if isinstance(workflow, dict)]

    def get_workflow_definition(self, workflow_id: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/api/v1/workflow/{quote(workflow_id, safe='')}",
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def run_workflow(
        self,
        workflow_id: str,
        *,
        dedup_key: str | None = None,
        workflow_input: dict[str, Any] | None = None,
        max_attempts: int = 1,
        origin_session_id: str | None = None,
        app_id: str | None = None,
        policy_id: str | None = None,
    ) -> dict[str, Any]:
        """Start a run; one with ``origin_session_id`` posts its exit event to
        that session."""
        body: dict[str, Any] = {}
        if max_attempts != 1:
            body["max_attempts"] = max_attempts
        if dedup_key is not None:
            body["dedup_key"] = dedup_key
        if workflow_input is not None:
            body["input"] = workflow_input
        if origin_session_id is not None:
            body["origin_session_id"] = origin_session_id
        if app_id is not None:
            body["app_id"] = app_id
        if policy_id is not None:
            body["policy_id"] = policy_id
        response = self._request(
            "POST",
            f"/api/v1/workflow/{quote(workflow_id, safe='')}/run",
            json_body=body,
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def list_workflow_runs(
        self, workflow_id: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        """A workflow's runs, newest first."""
        response = self._request(
            "GET",
            f"/api/v1/workflow/{quote(workflow_id, safe='')}/runs",
            query={"limit": limit},
        )
        runs = response.json()["data"].get("runs")
        return runs if isinstance(runs, list) else []

    def schedule_workflow(
        self,
        workflow_id: str,
        *,
        cron: str,
        until: float | None = None,
        run_now: bool = False,
        dedup_key: str | None = None,
        workflow_input: dict[str, Any] | None = None,
        max_attempts: int = 1,
        origin_session_id: str | None = None,
        app_id: str | None = None,
        policy_id: str | None = None,
    ) -> dict[str, Any]:
        """Schedule a workflow at the times of ``cron`` (UTC); one with
        ``origin_session_id`` reports to that session."""
        body: dict[str, Any] = {"cron": cron, "run_now": run_now}
        for key, value in (
            ("until", until),
            ("dedup_key", dedup_key),
            ("input", workflow_input),
            ("origin_session_id", origin_session_id),
            ("app_id", app_id),
            ("policy_id", policy_id),
        ):
            if value is not None:
                body[key] = value
        if max_attempts != 1:
            body["max_attempts"] = max_attempts
        response = self._request(
            "POST",
            f"/api/v1/workflow/{quote(workflow_id, safe='')}/schedules",
            json_body=body,
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def list_workflow_schedules(
        self, *, origin_session_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Schedules, newest first; ``origin_session_id`` keeps that session's."""
        query: dict[str, Any] = {"limit": limit}
        if origin_session_id is not None:
            query["origin_session_id"] = origin_session_id
        response = self._request("GET", "/api/v1/workflow-schedules", query=query)
        schedules = response.json()["data"].get("schedules")
        return (
            [s for s in schedules if isinstance(s, dict)] if isinstance(schedules, list) else []
        )

    def get_workflow_schedule(self, schedule_id: str) -> dict[str, Any]:
        response = self._request(
            "GET", f"/api/v1/workflow-schedules/{quote(schedule_id, safe='')}"
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def change_workflow_schedule(self, schedule_id: str, action: str) -> dict[str, Any]:
        """``pause``, ``resume`` or ``cancel`` a schedule."""
        response = self._request(
            "POST", f"/api/v1/workflow-schedules/{quote(schedule_id, safe='')}/{action}"
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def edit_workflow_schedule(self, schedule_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """Change a schedule's ``cron``, ``until`` (None removes the end), ``input``
        or ``max_attempts``; fields not in ``changes`` keep their values."""
        response = self._request(
            "PATCH",
            f"/api/v1/workflow-schedules/{quote(schedule_id, safe='')}",
            json_body=changes,
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def list_session_runs(self, session_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """The runs ``session_id`` started, every workflow's, newest first."""
        response = self._request(
            "GET",
            "/api/v1/workflow-runs",
            query={"origin_session_id": session_id, "limit": limit},
        )
        runs = response.json()["data"].get("runs")
        return [run for run in runs if isinstance(run, dict)] if isinstance(runs, list) else []

    def get_workflow_run(self, workflow_id: str, run_id: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/api/v1/workflow/{quote(workflow_id, safe='')}/runs/{quote(run_id, safe='')}",
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def resume_workflow_run(self, workflow_id: str, run_id: str) -> dict[str, Any]:
        response = self._request(
            "POST",
            f"/api/v1/workflow/{quote(workflow_id, safe='')}/runs/{quote(run_id, safe='')}/resume",
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    def cancel_workflow_run(self, workflow_id: str, run_id: str) -> dict[str, Any]:
        """Cancel a run: at once when it is queued, at its next step when it runs."""
        response = self._request(
            "POST",
            f"/api/v1/workflow/{quote(workflow_id, safe='')}/runs/{quote(run_id, safe='')}/cancel",
        )
        data = response.json()["data"]
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _workflow_events_path(workflow_id: str, run_id: str) -> str:
        return (
            f"/api/v1/workflow/{quote(workflow_id, safe='')}"
            f"/runs/{quote(run_id, safe='')}/events"
        )

    def stream_workflow_run(
        self, workflow_id: str, run_id: str
    ) -> Iterator[dict[str, Any]]:
        yield from self._stream(self._workflow_events_path(workflow_id, run_id))

    async def workflow_run_events(
        self, workflow_id: str, run_id: str
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield a workflow run's events to the end of its stream."""
        path = self._workflow_events_path(workflow_id, run_id)
        try:
            async for event in self._astream(path):
                yield event
        except httpx.HTTPError as exc:
            raise MashHostClientError(f"GET {path} failed: {exc}") from exc

    def close(self) -> None:
        self._session.close()
