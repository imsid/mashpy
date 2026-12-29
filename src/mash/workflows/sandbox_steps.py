"""Running a sandbox code step in the run's own folder of the policy's sandbox.

Each run gets a folder of its own in its policy's sandbox, under its own uid,
named from the run id. A step writes its code to
``steps/<ordinal>-a<attempt>/step.py`` there, runs it with the input as
JSON on stdin and stdout redirected to ``output.json`` next to it, and reads
that file back. Stderr comes back with a failure so the error says why.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from mash.sandbox.containers import STEP_READY_WAIT_SECONDS

from .definition import SandboxRunStep

if TYPE_CHECKING:
    from mash.runtime.host.host import Host

# A step without its own timeout gets this long.
DEFAULT_SANDBOX_STEP_TIMEOUT_SECONDS = 120.0
# The tail of a failed step's output kept in its error.
_ERROR_TAIL_CHARS = 2000


def run_folder_id(run_id: str) -> str:
    """The sandbox folder (and uid) a run's sandbox steps share."""
    return f"wfrun-{hashlib.sha256(run_id.encode()).hexdigest()[:16]}"


async def run_sandbox_step(
    host: "Host",
    step: SandboxRunStep,
    *,
    run_id: str,
    ordinal: int,
    attempt: int,
    policy_id: str | None,
    policy: dict[str, Any] | None,
    input_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Run the step's code and return the JSON object it wrote to stdout."""
    sandboxes = getattr(host, "get_sandboxes", lambda: None)()
    if sandboxes is None:
        raise RuntimeError("this host has no sandboxes, so it can't run sandbox steps")
    if not policy_id:
        raise RuntimeError("a sandbox step needs a run under a policy")
    if (policy or {}).get("sandbox") is False:
        raise RuntimeError(f"policy '{policy_id}' has no sandbox")

    await sandboxes.wait_ready(STEP_READY_WAIT_SECONDS)
    folder = run_folder_id(run_id)
    step_dir = f"steps/{ordinal}-a{attempt}"
    response = await sandboxes.write_file(
        policy_id, agent_id=folder, path=f"{step_dir}/step.py", data=step.code.encode()
    )
    if response.status_code >= 400:
        raise RuntimeError(
            f"sandbox step '{step.step_id}' could not write its code: {response.text}"
        )
    timeout = step.timeout_s or DEFAULT_SANDBOX_STEP_TIMEOUT_SECONDS
    result = await sandboxes.exec(
        policy_id,
        agent_id=folder,
        command=f"python3 {step_dir}/step.py > {step_dir}/output.json",
        timeout=timeout,
        stdin=json.dumps(input_snapshot, ensure_ascii=True),
    )
    output_text = str(result.get("output") or "")
    if result.get("timed_out"):
        raise RuntimeError(f"sandbox step '{step.step_id}' exceeded its {timeout}s timeout")
    if result.get("exit_code") != 0:
        raise RuntimeError(
            f"sandbox step '{step.step_id}' exited with {result.get('exit_code')}: "
            f"{output_text[-_ERROR_TAIL_CHARS:]}"
        )
    response = await sandboxes.read_file(
        policy_id, agent_id=folder, path=f"{step_dir}/output.json"
    )
    if response.status_code >= 400:
        raise RuntimeError(
            f"sandbox step '{step.step_id}' output could not be read: {response.text}"
        )
    try:
        output = json.loads(response.content or b"")
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"sandbox step '{step.step_id}' must print one JSON object on stdout: {exc}"
        ) from exc
    if not isinstance(output, dict):
        raise RuntimeError(f"sandbox step '{step.step_id}' must print a JSON object")
    return output


__all__ = ["DEFAULT_SANDBOX_STEP_TIMEOUT_SECONDS", "run_folder_id", "run_sandbox_step"]
