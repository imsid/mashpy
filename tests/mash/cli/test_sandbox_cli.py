"""``mash sandbox ls``, ``stop`` and ``shell`` go through the host."""

from __future__ import annotations

import time
from argparse import Namespace

import httpx
import pytest

from mash.cli import app as cli_main
from mash.cli.client import MashHostClient
from mash.cli.render import RichRenderer
from mash.cli.sandbox import _run_shell, sandbox_rows, shell_exit


def test_ls_rows_show_uptime_and_calls_in_flight() -> None:
    rows = sandbox_rows(
        [
            {
                "policy_id": "p-1",
                "name": "mash-sandbox-abc",
                "running": True,
                "status": "Up 1 hour",
                "started_at": time.time() - 3700,
                "in_flight": 2,
            },
            {"policy_id": "p-2", "name": "sb-2", "running": False, "status": "", "started_at": None},
        ]
    )
    assert rows == [
        ["p-1", "Up 1 hour", "1h01m", "2 calls", "mash-sandbox-abc"],
        ["p-2", "stopped", "-", "-", "sb-2"],
    ]


def test_the_shell_exits_with_the_status_bash_exited_with() -> None:
    renderer = RichRenderer()
    assert shell_exit(1000, "exit 3", renderer) == 3
    assert shell_exit(1000, "", renderer) == 0
    assert shell_exit(4404, "agent 'x' has not used this sandbox yet", renderer) == 1


def test_connection_flags_go_before_or_after_the_subcommand() -> None:
    parser = cli_main.build_parser()
    before = parser.parse_args(["sandbox", "--api-base-url", "http://h", "ls"])
    after = parser.parse_args(["sandbox", "stop", "p-1", "--api-key", "k"])
    assert before.api_base_url == "http://h"
    assert (after.policy_id, after.api_key) == ("p-1", "k")


def test_stop_and_list_call_the_host() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.raw_path.decode()))
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"policy_id": "p-1"}]})
        return httpx.Response(200, json={"data": {"policy_id": "p-1", "stopped": True}})

    client = MashHostClient("http://h", api_key="k", transport=httpx.MockTransport(handler))
    assert client.list_sandboxes() == [{"policy_id": "p-1"}]
    assert client.stop_sandbox("p 1")["stopped"] is True
    assert seen == [("GET", "/api/v1/sandboxes"), ("POST", "/api/v1/sandboxes/p%201/stop")]


def test_the_shell_url_is_a_websocket_with_the_key() -> None:
    url, headers = MashHostClient("https://h.example/", api_key="k").sandbox_shell_url(
        "p-1", {"agent": "builder", "cols": "80"}
    )
    assert url == "wss://h.example/api/v1/sandboxes/p-1/shell?agent=builder&cols=80"
    assert headers == {"Authorization": "Bearer k"}


def test_a_shell_needs_an_agent_or_root(capsys) -> None:
    def never(*_):
        pytest.fail("no connection without an agent or root")

    assert _run_shell(Namespace(agent=None, root=False, policy_id="p-1"), never) == 1
    assert "name an agent" in capsys.readouterr().out


def test_a_refused_shell_says_whether_the_key_or_the_setting_is_why() -> None:
    from mash.cli.sandbox import ShellRefused, _refusal

    def host(status: int) -> MashHostClient:
        transport = httpx.MockTransport(
            lambda _: httpx.Response(status, json={"data": []} if status == 200 else {"error": {"code": "UNAUTHORIZED", "message": "no"}})
        )
        return MashHostClient("http://h", api_key="k", transport=transport)

    refused = ShellRefused("the host refused the shell (403)", 403)
    assert _refusal(refused, host(401)) == "the host refused the API key"
    assert "MASH_SANDBOX_SHELL=1" in _refusal(refused, host(200))
    other = ShellRefused("the host refused the shell (500)", 500)
    assert _refusal(other, host(200)) == "the host refused the shell (500)"
