"""Sandbox code steps: code runs in the run's folder, JSON in on stdin, out on stdout."""

from __future__ import annotations

import json
import unittest
from typing import Any, cast

from mash.workflows.definition import SandboxRunStep
from mash.workflows.sandbox_steps import run_folder_id, run_sandbox_step


class _Response:
    def __init__(self, status_code: int = 200, content: bytes = b"") -> None:
        self.status_code = status_code
        self.content = content
        self.text = content.decode()


class _Sandboxes:
    """Runs the step's code locally by evaluating a canned output."""

    def __init__(self, *, output: Any = None, exit_code: int = 0, stdout_file: bytes | None = None) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[dict[str, Any]] = []
        self.output = output
        self.exit_code = exit_code
        self.stdout_file = stdout_file

    async def wait_ready(self, timeout: float) -> None:
        pass

    async def write_file(self, policy_id: str, *, agent_id: str, path: str, data: bytes) -> _Response:
        self.calls.append({"write": path, "policy_id": policy_id, "agent_id": agent_id})
        self.files[path] = data
        return _Response(201)

    async def exec(self, policy_id: str, *, agent_id: str, command: str, timeout: float, stdin: str | None = None) -> dict[str, Any]:
        self.calls.append({"exec": command, "stdin": stdin, "timeout": timeout, "agent_id": agent_id})
        out_path = command.split("> ")[-1]
        if self.stdout_file is not None:
            self.files[out_path] = self.stdout_file
        elif self.output is not None:
            self.files[out_path] = json.dumps(self.output).encode()
        return {"output": "Traceback: boom" if self.exit_code else "", "exit_code": self.exit_code, "timed_out": False}

    async def read_file(self, policy_id: str, *, agent_id: str, path: str) -> _Response:
        if path not in self.files:
            return _Response(404, b"not found")
        return _Response(200, self.files[path])


class _Host:
    def __init__(self, sandboxes: Any) -> None:
        self._sandboxes = sandboxes

    def get_sandboxes(self) -> Any:
        return self._sandboxes


STEP = SandboxRunStep(
    step_id="cheapest",
    code="import json,sys\nprint(json.dumps({'low': min(json.load(sys.stdin)['prices'])}))",
    input_schema=None,
    output_schema={"type": "object"},
    timeout_s=None,
)


async def _run(sandboxes: Any, *, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    return await run_sandbox_step(
        cast(Any, _Host(sandboxes)),
        STEP,
        run_id="mw:r:wf:abc",
        ordinal=1,
        attempt=1,
        policy_id="p-1",
        policy=policy or {},
        input_snapshot={"prices": [3, 1]},
    )


class SandboxStepTests(unittest.IsolatedAsyncioTestCase):
    async def test_code_runs_in_the_runs_folder_with_json_on_stdin(self) -> None:
        sandboxes = _Sandboxes(output={"low": 1})

        output = await _run(sandboxes)

        self.assertEqual(output, {"low": 1})
        folder = run_folder_id("mw:r:wf:abc")
        self.assertEqual(sandboxes.calls[0]["agent_id"], folder)
        self.assertEqual(sandboxes.files["steps/1-a1/step.py"], STEP.code.encode())
        self.assertEqual(sandboxes.calls[1]["stdin"], json.dumps({"prices": [3, 1]}))
        self.assertIn("> steps/1-a1/output.json", sandboxes.calls[1]["exec"])

    async def test_a_nonzero_exit_fails_with_the_output(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "exited with 1: Traceback: boom"):
            await _run(_Sandboxes(exit_code=1))

    async def test_output_must_be_a_json_object(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "must print one JSON object"):
            await _run(_Sandboxes(stdout_file=b"not json"))
        with self.assertRaisesRegex(RuntimeError, "must print a JSON object"):
            await _run(_Sandboxes(stdout_file=b"[1, 2]"))

    async def test_a_policy_without_a_sandbox_is_refused(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "has no sandbox"):
            await _run(_Sandboxes(output={}), policy={"sandbox": False})

    async def test_a_host_without_sandboxes_is_refused(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "no sandboxes"):
            await _run(None)

    def test_the_folder_name_is_a_valid_sandbox_agent_id(self) -> None:
        import re

        self.assertRegex(run_folder_id("mw:r:wf:abc"), re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
