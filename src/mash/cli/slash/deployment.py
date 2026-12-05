"""Deployment slash commands."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

from rich.markup import escape

from ..client import MashHostClientError
from ..commands import Command
from ..render import clip
from .groups import GROUP_DEPLOYMENT


def _host_members(host: dict) -> list[dict]:
    agents = host.get("agents")
    if not isinstance(agents, list):
        return []
    return [member for member in agents if isinstance(member, dict)]


def _host_workflow_ids(host: dict) -> set[str]:
    workflows = host.get("workflows")
    if not isinstance(workflows, list):
        return set()
    return {str(workflow_id) for workflow_id in workflows}


def _summary(description: str) -> str:
    """A description's first sentence, on one line, for a table cell."""
    paragraph = " ".join(description.strip().split("\n\n")[0].split())
    first = re.split(r"(?<=[.!?])\s+(?=[A-Z`(])", paragraph, maxsplit=1)[0]
    return first


RUN_USAGE = (
    "Usage: /workflow run <workflow_id> [dedup_key] [--attempts N] [--no-follow] "
    "[--input JSON_OBJECT]"
)
SCHEDULE_USAGE = (
    "Usage: /workflow schedule <workflow_id> --cron MIN HOUR DAY MONTH WEEKDAY "
    "[--for 2h] [--now] [--key KEY] [--attempts N] [--input JSON_OBJECT]  (cron in UTC)"
)
EDIT_USAGE = (
    "Usage: /workflow edit <schedule_id> [--cron MIN HOUR DAY MONTH WEEKDAY] "
    "[--for 2h | --no-end] [--attempts N] [--input JSON_OBJECT]  (cron in UTC; "
    "--input replaces the whole input)"
)
_ENDED_RUN_STATUSES = {"completed", "failed", "cancelled"}
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$")
_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def _seconds(text: str) -> float | None:
    """``300``, ``30s``, ``5m``, ``2h`` or ``7d`` in seconds; None if malformed."""
    match = _DURATION.match(text.strip().lower())
    if match is None:
        return None
    return float(match.group(1)) * _UNIT_SECONDS[match.group(2)]


def _split_input(words: list[str], usage: str) -> tuple[list[str], dict | None] | str:
    """The words before ``--input`` and the input JSON after it, or the error.

    Everything after ``--input`` is the input JSON, so JSON that holds a flag's
    name stays input.
    """
    remaining = list(words)
    if "--input" not in remaining:
        return remaining, None
    index = remaining.index("--input")
    raw_input = " ".join(remaining[index + 1 :]).strip()
    remaining = remaining[:index]
    if not raw_input:
        return usage
    if len(raw_input) >= 2 and raw_input[0] == raw_input[-1] and raw_input[0] in {"'", '"'}:
        raw_input = raw_input[1:-1]
    try:
        workflow_input = json.loads(raw_input)
    except json.JSONDecodeError as exc:
        return f"Workflow input must be valid JSON: {exc.msg}"
    if not isinstance(workflow_input, dict):
        return "Workflow input must be a JSON object"
    return remaining, workflow_input


def _attempts(values: dict[str, str]) -> int | str:
    if "--attempts" not in values:
        return 1
    try:
        return int(values["--attempts"])
    except ValueError:
        return "--attempts takes a whole number"


def _parse_run_args(words: list[str]) -> dict | str:
    """``/workflow run``'s arguments, or the error to print."""
    if not words or not words[0].strip():
        return RUN_USAGE
    split = _split_input(words[1:], RUN_USAGE)
    if isinstance(split, str):
        return split
    remaining, workflow_input = split
    follow = True
    values: dict[str, str] = {}
    positional: list[str] = []
    tokens = iter(remaining)
    for token in tokens:
        if token == "--no-follow":
            follow = False
        elif token == "--attempts":
            value = next(tokens, None)
            if value is None:
                return RUN_USAGE
            values[token] = value
        elif token.startswith("--"):
            return RUN_USAGE
        else:
            positional.append(token)
    if len(positional) > 1:
        return RUN_USAGE
    max_attempts = _attempts(values)
    if isinstance(max_attempts, str):
        return max_attempts
    return {
        "workflow_id": words[0].strip(),
        "dedup_key": (positional[0].strip() or None) if positional else None,
        "workflow_input": workflow_input,
        "follow": follow,
        "max_attempts": max_attempts,
    }


def _parse_schedule_args(words: list[str]) -> dict | str:
    """``/workflow schedule``'s arguments, or the error to print.

    ``--cron`` takes the next five words, or one word that holds all five
    (``mash workflow schedule --cron "0 7 * * *"``), quotes stripped.
    """
    if not words or not words[0].strip() or words[0].startswith("--"):
        return SCHEDULE_USAGE
    split = _split_input(words[1:], SCHEDULE_USAGE)
    if isinstance(split, str):
        return split
    remaining, workflow_input = split
    cron = None
    run_now = False
    values: dict[str, str] = {}
    tokens = iter(remaining)
    for token in tokens:
        if token == "--now":
            run_now = True
        elif token == "--cron":
            first = next(tokens, None)
            cron = _cron_words(first, tokens) if first is not None else None
            if cron is None:
                return SCHEDULE_USAGE
        elif token in ("--for", "--key", "--attempts"):
            value = next(tokens, None)
            if value is None:
                return SCHEDULE_USAGE
            values[token] = value
        else:
            return SCHEDULE_USAGE
    if cron is None:
        return SCHEDULE_USAGE
    until = None
    if "--for" in values:
        lifetime = _seconds(values["--for"])
        if lifetime is None:
            return "--for takes a duration like 300, 30s, 10m, 2h or 7d"
        until = time.time() + lifetime
    max_attempts = _attempts(values)
    if isinstance(max_attempts, str):
        return max_attempts
    return {
        "workflow_id": words[0].strip(),
        "cron": cron,
        "until": until,
        "run_now": run_now,
        "dedup_key": values.get("--key"),
        "workflow_input": workflow_input,
        "max_attempts": max_attempts,
    }


def _cron_words(first: str, tokens) -> str | None:
    """Five cron fields from ``first`` and the words after it, or None if short."""
    fields = first.strip("\"'").split()
    while len(fields) < 5:
        more = next(tokens, None)
        if more is None:
            return None
        fields.extend(more.strip("\"'").split())
    return " ".join(fields)


def _parse_edit_args(words: list[str]) -> dict | str:
    """``/workflow edit``'s arguments as the schedule's changes, or the error to print."""
    if not words or not words[0].strip() or words[0].startswith("--"):
        return EDIT_USAGE
    split = _split_input(words[1:], EDIT_USAGE)
    if isinstance(split, str):
        return split
    remaining, workflow_input = split
    changes: dict = {}
    if workflow_input is not None:
        changes["input"] = workflow_input
    tokens = iter(remaining)
    for token in tokens:
        if token == "--cron":
            first = next(tokens, None)
            cron = _cron_words(first, tokens) if first is not None else None
            if cron is None:
                return EDIT_USAGE
            changes["cron"] = cron
        elif token == "--no-end":
            changes["until"] = None
        elif token in ("--for", "--attempts"):
            value = next(tokens, None)
            if value is None:
                return EDIT_USAGE
            if token == "--attempts":
                attempts = _attempts({"--attempts": value})
                if isinstance(attempts, str):
                    return attempts
                changes["max_attempts"] = attempts
            else:
                lifetime = _seconds(value)
                if lifetime is None:
                    return "--for takes a duration like 300, 30s, 10m, 2h or 7d"
                changes["until"] = time.time() + lifetime
        else:
            return EDIT_USAGE
    if "--for" in remaining and "--no-end" in remaining:
        return "Pass --for or --no-end, not both"
    if not changes:
        return EDIT_USAGE
    return {"schedule_id": words[0].strip(), "changes": changes}


def _render_run(ctx, run: dict, workflow_id: str) -> None:
    """A run's fields, its steps and its output."""
    rows = [
        ["run_id", str(run.get("run_id") or "")],
        ["workflow_id", str(run.get("workflow_id") or workflow_id)],
        ["schedule_id", str(run.get("schedule_id") or "")],
        ["dedup_key", str(run.get("dedup_key") or "")],
        ["status", str(run.get("status") or "")],
        ["max_attempts", str(run.get("max_attempts") or 1)],
        ["origin_session_id", str(run.get("origin_session_id") or "")],
        ["created_at", _clock(run.get("created_at"))],
        ["started_at", _clock(run.get("started_at"))],
        ["finished_at", _clock(run.get("finished_at"))],
        ["error", str(run.get("error") or "")],
    ]
    ctx.renderer.table(["Field", "Value"], rows)
    steps = [step for step in run.get("steps") or [] if isinstance(step, dict)]
    if steps:
        ctx.renderer.table(
            ["Step", "Kind", "Status", "Attempt"],
            [
                [
                    str(step.get("step_id") or ""),
                    str(step.get("kind") or ""),
                    str(step.get("status") or ""),
                    str(step.get("attempt") or 1),
                ]
                for step in steps
            ],
        )
    result = run.get("result")
    if isinstance(result, dict):
        ctx.renderer.print(json.dumps(result, ensure_ascii=True, indent=2))


def _schedule_status(schedule: dict) -> str:
    status = str(schedule.get("status") or "")
    if schedule.get("end_reason"):
        return f"{status} ({schedule['end_reason']})"
    if status == "paused" and int(schedule.get("failures") or 0) >= 3:
        return f"{status} ({schedule['failures']} failed runs)"
    return status


def _render_schedules(ctx, schedules: list[dict]) -> None:
    # The schedule id names the workflow: ms:<runner>:<workflow>:<token>.
    ctx.renderer.table(
        ["Schedule", "Status", "Cron (UTC)", "Next run (UTC)", "Runs"],
        [
            [
                str(schedule.get("schedule_id") or ""),
                _schedule_status(schedule),
                str(schedule.get("cron") or ""),
                _utc(schedule.get("next_fire_at"), label=False),
                str(schedule.get("fires") or 0),
            ]
            for schedule in schedules
        ],
    )


def _render_schedule(ctx, schedule: dict) -> None:
    """A schedule's fields, its newest runs and its last output, in UTC like its cron."""
    rows = [
        ["schedule_id", str(schedule.get("schedule_id") or "")],
        ["workflow_id", str(schedule.get("workflow_id") or "")],
        ["status", _schedule_status(schedule)],
        ["cron", f"{schedule.get('cron') or ''} (UTC)"],
        ["until", _utc(schedule.get("until"))],
        ["next_run", _utc(schedule.get("next_fire_at"))],
        ["runs", str(schedule.get("fires") or 0)],
        ["failures_in_a_row", str(schedule.get("failures") or 0)],
        ["max_attempts", str(schedule.get("max_attempts") or 1)],
        ["input", json.dumps(schedule.get("workflow_input") or {}, ensure_ascii=True)],
        ["origin_session_id", str(schedule.get("origin_session_id") or "")],
        ["created_at", _utc(schedule.get("created_at"))],
        ["ended_at", _utc(schedule.get("ended_at"))],
    ]
    ctx.renderer.table(["Field", "Value"], rows)
    runs = [run for run in schedule.get("runs") or [] if isinstance(run, dict)]
    if runs:
        ctx.renderer.table(
            ["Run", "Status", "Started (UTC)", "Ended (UTC)"],
            [
                [
                    str(run.get("run_id") or ""),
                    str(run.get("status") or ""),
                    _utc(run.get("started_at"), label=False),
                    _utc(run.get("finished_at"), label=False),
                ]
                for run in runs
            ],
        )
    output = schedule.get("last_output")
    if isinstance(output, dict):
        ctx.renderer.print(json.dumps(output, ensure_ascii=True, indent=2))


_CLOSED_EVENTS = {"completed", "failed", "cancelled"}


def _render_session_runs(ctx, shell) -> None:
    """This conversation's schedules and runs, newest first, then the reports
    of the runs and schedules that ended since the last ones shown."""
    schedules = ctx.client.list_workflow_schedules(origin_session_id=ctx.session_id)
    runs = ctx.client.list_session_runs(ctx.session_id)
    if schedules:
        _render_schedules(ctx, schedules)
    if not runs and not schedules:
        ctx.renderer.warn("This conversation hasn't started any workflow runs or schedules.")
    elif runs:
        ctx.renderer.table(
            ["Run", "Workflow", "Status", "Schedule", "Ended"],
            [
                [
                    str(run.get("run_id") or ""),
                    str(run.get("workflow_id") or ""),
                    str(run.get("status") or ""),
                    str(run.get("schedule_id") or "once"),
                    _clock(run.get("finished_at")),
                ]
                for run in runs
            ],
        )
    _render_new_reports(ctx, shell)


def _render_new_reports(ctx, shell) -> None:
    """Print the companion's report on each run that ended after the last
    report shown. A report still being written waits for the next call."""
    after = shell.reports_seen_seq
    events: list[dict] = []
    while True:
        page = ctx.client.list_events(ctx.session_id, after_seq=after, limit=200)
        events.extend(page)
        if len(page) < 200:
            break
        after = int(page[-1].get("seq") or after)
    for event in events:
        if event.get("source") != "workflow":
            continue
        if str(event.get("status") or "") not in _CLOSED_EVENTS:
            # Shown once it closes; nothing after it is marked seen.
            return
        ctx.renderer.print()
        # The event line without its output dump: the report says what it found.
        ctx.renderer.muted(str(event.get("message") or "").split(" Output:")[0])
        response = event.get("response") if isinstance(event.get("response"), dict) else {}
        text = str(response.get("text") or "").strip()
        if event.get("status") == "completed" and text:
            ctx.renderer.markdown(text)
        else:
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            ctx.renderer.warn(
                f"The companion couldn't write this report: {error.get('message') or event.get('status')}"
            )
        shell.reports_seen_seq = max(shell.reports_seen_seq, int(event.get("seq") or 0))
    if events:
        # Every event up to here is shown or isn't a report.
        shell.reports_seen_seq = max(
            shell.reports_seen_seq, max(int(e.get("seq") or 0) for e in events)
        )


def _utc(value, *, label: bool = True) -> str:
    """An epoch time as ``YYYY-MM-DD HH:MM UTC``, or empty: schedules are in UTC."""
    if value in (None, ""):
        return ""
    try:
        text = datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)
    return f"{text} UTC" if label else text


def _clock(value) -> str:
    """An epoch time as local ``YYYY-MM-DD HH:MM:SS``, or empty."""
    if value in (None, ""):
        return ""
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)


def register(shell) -> None:
    def add(
        name: str, help: str, handler, group: str, aliases: tuple[str, ...] = ()
    ) -> None:
        shell.command_registry.register(
            Command(name=name, help=help, handler=handler, aliases=aliases, group=group)
        )

    def agents_command(ctx, _args: list[str]) -> None:
        """The agents this REPL's requests can reach, as the companion sees them."""
        if ctx.on_host:
            members = _host_members(ctx.client.get_host())
            if not members:
                ctx.renderer.warn("The host has no agents.")
                return
        else:
            agent = ctx.client.get_agent(ctx.agent_id).get("agent")
            members = [agent] if isinstance(agent, dict) else []
        for index, member in enumerate(members):
            metadata = member.get("metadata") or {}
            agent_id = str(member.get("agent_id") or "")
            name = str(metadata.get("display_name") or "")
            if index:
                ctx.renderer.print()
            ctx.renderer.print(
                f"[agent]{escape(agent_id)}[/agent]"
                + (f" [muted]· {escape(name)}[/muted]" if name else "")
            )
            description = str(metadata.get("description") or "")
            if description:
                ctx.renderer.print(f"  {escape(description)}")
            capabilities = [str(item) for item in metadata.get("capabilities") or []]
            if capabilities:
                ctx.renderer.muted(f"  Capabilities: {escape(', '.join(capabilities))}")
            guidance = str(metadata.get("usage_guidance") or "")
            if guidance:
                ctx.renderer.muted(f"  Use for: {escape(guidance)}")

    def tools_command(ctx, _args: list[str]) -> None:
        agents = _target_agents(ctx)

        def rows(items: list[dict], key: str) -> list[list[str]]:
            found = []
            for item in items:
                used_by = sorted(set(item.get("agents") or []) & agents)
                described = item.get(key) or {}
                if used_by:
                    found.append(
                        [
                            escape(str(described.get("name") or "")),
                            escape(", ".join(used_by)),
                            escape(_summary(str(described.get("description") or ""))),
                        ]
                    )
            return sorted(found)

        tools = rows(ctx.client.list_tools(), "tool")
        skills = rows(ctx.client.list_skills(), "skill")
        if not tools and not skills:
            ctx.renderer.warn("These agents have no tools or skills.")
            return
        if tools:
            ctx.renderer.table(["Tool", "Agents", "Does"], tools)
        if skills:
            ctx.renderer.table(["Skill", "Agents", "Does"], skills)

    def workflow_command(ctx, args: list[str]) -> None:
        # Bare `/workflow` behaves like `/workflow list`.
        subcommand = args[0].strip().lower() if args else "list"
        if subcommand == "list":
            workflows = ctx.client.list_workflows()
            if ctx.on_host:
                members = _host_workflow_ids(ctx.client.get_host())
                workflows = [w for w in workflows if str(w.get("workflow_id") or "") in members]
            if not workflows:
                if ctx.on_host:
                    ctx.renderer.warn("The host has no workflows.")
                else:
                    ctx.renderer.warn("No workflows registered.")
                return
            rows = []
            for workflow in workflows:
                rendered_steps = []
                steps = workflow.get("step_preview")
                if isinstance(steps, list):
                    for step in steps:
                        if not isinstance(step, dict):
                            continue
                        step_id = str(step.get("step_id") or "")
                        kind = str(step.get("kind") or "")
                        rendered_steps.append(f"{step_id} ({kind})")
                step_count = int(workflow.get("step_count") or 0)
                if step_count > len(rendered_steps):
                    rendered_steps.append(f"+{step_count - len(rendered_steps)} more")
                rows.append(
                    [
                        str(workflow.get("workflow_id") or ""),
                        ", ".join(rendered_steps),
                    ]
                )
            ctx.renderer.table(["Workflow ID", "Steps"], rows)
            return

        if subcommand == "run":
            parsed = _parse_run_args(args[1:])
            if isinstance(parsed, str):
                # Usage text holds [options], which Rich would read as markup.
                ctx.renderer.error(escape(parsed))
                return
            workflow_id = parsed["workflow_id"]
            if ctx.on_host:
                members = _host_workflow_ids(ctx.client.get_host())
                if workflow_id not in members:
                    ctx.renderer.error(
                        f"Workflow '{workflow_id}' is not one of the host's workflows. "
                        "Use /workflow list to see them."
                    )
                    return
            # A run the REPL doesn't follow to its end reports back to this
            # conversation with an exit event; one it follows needn't.
            follow = parsed["follow"]
            report_back = ctx.interactive and not follow
            run = ctx.client.run_workflow(
                workflow_id,
                dedup_key=parsed["dedup_key"],
                workflow_input=parsed["workflow_input"],
                max_attempts=parsed["max_attempts"],
                origin_session_id=ctx.session_id if report_back else None,
                # A workflow of code steps runs without an app or a policy.
                app_id=ctx.app_id or None,
                policy_id=ctx.policy_id or None,
            )
            ctx.renderer.info(f"Workflow: {run.get('workflow_id') or workflow_id}")
            run_id = str(run.get("run_id") or "")
            ctx.renderer.info(f"Run ID: {run_id}")
            if not run_id or not follow:
                ctx.renderer.info(f"Status: {run.get('status') or ''}")
                if report_back:
                    ctx.renderer.muted("It reports back to this conversation when it ends.")
                return

            for event in ctx.client.stream_workflow_run(workflow_id, run_id):
                event_name = str(event.get("event") or "")
                payload = event.get("data")
                if not isinstance(payload, dict):
                    continue
                step_id = str(payload.get("step_id") or "")
                step_label = f"Workflow step {step_id}" if step_id else "Workflow step"

                if event_name == "step.started":
                    ctx.renderer.info(f"{step_label} started")
                    continue

                if event_name == "step.completed":
                    ctx.renderer.info(f"{step_label} completed")
                    continue

                if event_name == "step.failed":
                    error = (payload.get("payload") or {}).get("error")
                    ctx.renderer.error(str(error or f"{step_label} failed"))
                    continue

                if event_name == "workflow.completed":
                    ctx.renderer.info("Workflow status: completed")
                    result = payload.get("result")
                    if isinstance(result, dict):
                        shell.render_workflow_result(workflow_id, result)
                    continue

                if event_name == "workflow.error":
                    error = payload.get("error")
                    status = str(payload.get("status") or "")
                    if status == "cancelled":
                        ctx.renderer.warn("Workflow status: cancelled")
                    else:
                        ctx.renderer.error(str(error or "workflow stream failed"))
                    return
            return

        if subcommand == "schedule":
            parsed = _parse_schedule_args(args[1:])
            if isinstance(parsed, str):
                # Usage text holds [options], which Rich would read as markup.
                ctx.renderer.error(escape(parsed))
                return
            workflow_id = parsed["workflow_id"]
            if ctx.on_host and workflow_id not in _host_workflow_ids(ctx.client.get_host()):
                ctx.renderer.error(
                    f"Workflow '{workflow_id}' is not one of the host's workflows. "
                    "Use /workflow list to see them."
                )
                return
            schedule = ctx.client.schedule_workflow(
                workflow_id,
                cron=parsed["cron"],
                until=parsed["until"],
                run_now=parsed["run_now"],
                dedup_key=parsed["dedup_key"],
                workflow_input=parsed["workflow_input"],
                max_attempts=parsed["max_attempts"],
                # A schedule reports to the conversation that set it up.
                origin_session_id=ctx.session_id if ctx.interactive else None,
                app_id=ctx.app_id or None,
                policy_id=ctx.policy_id or None,
            )
            ctx.renderer.info(f"Schedule ID: {schedule.get('schedule_id') or ''}")
            ctx.renderer.info(
                f"Runs {workflow_id} at cron {schedule.get('cron')} (UTC)"
                + (f" until {_utc(schedule.get('until'))}" if schedule.get("until") else "")
            )
            if schedule.get("next_fire_at"):
                ctx.renderer.info(f"Next run: {_utc(schedule.get('next_fire_at'))}")
            elif schedule.get("fires"):
                ctx.renderer.info("The first run has started.")
            if ctx.interactive:
                ctx.renderer.muted(
                    "Its runs report here when they notify or fail; /workflow runs shows them."
                )
            return

        if subcommand == "edit":
            parsed = _parse_edit_args(args[1:])
            if isinstance(parsed, str):
                ctx.renderer.error(escape(parsed))
                return
            schedule = ctx.client.edit_workflow_schedule(parsed["schedule_id"], parsed["changes"])
            _render_schedule(ctx, schedule)
            return

        if subcommand == "schedules":
            schedules = ctx.client.list_workflow_schedules()
            if not schedules:
                ctx.renderer.warn("No workflow schedules.")
                return
            _render_schedules(ctx, schedules)
            return

        if subcommand == "runs":
            _render_session_runs(ctx, shell)
            return

        ids = [arg.strip() for arg in args[1:3] if arg.strip()]
        if subcommand in ("status", "pause", "resume", "cancel") and len(ids) == 1:
            # One id: a schedule.
            schedule_id = ids[0]
            if subcommand == "status":
                _render_schedule(ctx, ctx.client.get_workflow_schedule(schedule_id))
                return
            schedule = ctx.client.change_workflow_schedule(schedule_id, subcommand)
            status = _schedule_status(schedule)
            if subcommand == "resume" and schedule.get("next_fire_at"):
                status += f", next run {_utc(schedule.get('next_fire_at'))}"
            ctx.renderer.info(f"Schedule {schedule.get('schedule_id') or schedule_id}: {status}")
            return

        if subcommand in ("status", "resume", "cancel"):
            # Runs are read by id, so a composed run, which no host lists,
            # reads like a registered one.
            if len(ids) < 2:
                ctx.renderer.error(
                    f"Usage: /workflow {subcommand} <schedule_id> | "
                    f"/workflow {subcommand} <workflow_id> <run_id>"
                )
                return
            workflow_id, run_id = ids
            if subcommand == "status":
                _render_run(ctx, ctx.client.get_workflow_run(workflow_id, run_id), workflow_id)
                return
            if subcommand == "resume":
                run = ctx.client.resume_workflow_run(workflow_id, run_id)
                ctx.renderer.info(
                    f"Resumed run {run.get('run_id') or run_id} "
                    f"(status {run.get('status') or 'unknown'})"
                )
                return
            run = ctx.client.cancel_workflow_run(workflow_id, run_id)
            status = str(run.get("status") or "unknown")
            if status == "cancelled":
                ctx.renderer.info(f"Cancelled run {run.get('run_id') or run_id}")
            elif status in _ENDED_RUN_STATUSES:
                ctx.renderer.warn(f"Run {run.get('run_id') or run_id} had already ended ({status})")
            else:
                ctx.renderer.info(
                    f"Cancelling run {run.get('run_id') or run_id}: it stops at its next step"
                )
            return

        ctx.renderer.error(
            escape(
                "Usage: /workflow [list|run|schedule|schedules|edit|runs|status|pause|resume|cancel] ..."
            )
        )

    def memory_command(ctx, args: list[str]) -> None:
        usage = "Usage: /memory | /memory add <text> | /memory forget <id>"
        try:
            if not args:
                try:
                    cortex = ctx.client.get_cortex_app(ctx.app_id)
                except MashHostClientError as exc:
                    if exc.code != "CORTEX_NOT_FOUND":
                        raise
                    ctx.renderer.warn("Nothing is remembered in this app yet.")
                    return
                profile = str(cortex.get("profile") or "").strip()
                if profile:
                    ctx.renderer.markdown(profile)
                entries = ctx.client.list_cortex_entries(ctx.app_id)
                if entries:
                    ctx.renderer.table(
                        ["ID", "Topic", "Remembered", "From"],
                        [
                            [
                                escape(str(entry.get("entry_id") or "")[:8]),
                                escape(str(entry.get("topic") or "")),
                                escape(clip(str(entry.get("content") or ""), 70)),
                                "the app"
                                if entry.get("origin") == "app"
                                else "conversations",
                            ]
                            for entry in entries
                        ],
                    )
                elif not profile:
                    ctx.renderer.warn("Nothing is remembered in this app yet.")
                return
            if args[0] == "add" and len(args) > 1:
                text = " ".join(args[1:]).strip()
                # "topic: fact" names the topic; otherwise it is a note.
                topic, _, content = text.partition(":")
                if not content.strip() or len(topic) > 60:
                    topic, content = "note", text
                entry = ctx.client.create_cortex_entry(
                    ctx.app_id, topic=topic.strip(), content=content.strip()
                )
                ctx.renderer.info(
                    f"Remembered ({escape(str(entry.get('entry_id') or '')[:8])})."
                )
                return
            if args[0] == "forget" and len(args) == 2:
                entries = ctx.client.list_cortex_entries(ctx.app_id, limit=200)
                matches = [
                    entry
                    for entry in entries
                    if str(entry.get("entry_id") or "").startswith(args[1])
                ]
                if len(matches) != 1:
                    ctx.renderer.error(
                        f"No entry matches '{args[1]}'."
                        if not matches
                        else f"'{args[1]}' matches {len(matches)} entries; type more of the id."
                    )
                    return
                ctx.client.delete_cortex_entry(ctx.app_id, str(matches[0]["entry_id"]))
                ctx.renderer.info(
                    f"Forgot: {escape(clip(str(matches[0].get('content') or ''), 70))}"
                )
                return
            ctx.renderer.error(usage)
        except MashHostClientError as exc:
            # Without Cortex the deployment has no such routes.
            if exc.status_code == 404 and exc.code != "CORTEX_NOT_FOUND":
                ctx.renderer.warn("Cortex is not enabled on this deployment.")
                return
            raise

    def browser_command(ctx, args: list[str]) -> None:
        if not args:
            sites = ctx.client.list_browser_sites(ctx.policy_id)
            if not sites:
                ctx.renderer.warn("The policy's browser is not signed in to any site.")
                return
            ctx.renderer.table(
                ["Site", "Cookies"],
                [
                    [
                        escape(str(site.get("domain") or "")),
                        str(site.get("cookies") or 0),
                    ]
                    for site in sites
                ],
            )
            return
        if args[0] == "forget" and len(args) == 2:
            cleared = ctx.client.clear_browser_site(ctx.policy_id, args[1])
            count = int(cleared.get("cookies") or 0)
            ctx.renderer.info(
                f"Signed out of {escape(args[1])} "
                f"({count} cookie{'' if count == 1 else 's'} removed)."
            )
            return
        ctx.renderer.error("Usage: /browser | /browser forget <site>")

    def _target_agents(ctx) -> set[str]:
        if not ctx.on_host:
            return {ctx.agent_id}
        members = _host_members(ctx.client.get_host())
        return {str(member.get("agent_id") or "") for member in members}

    add(
        "agents",
        "The agents your requests can reach and what each is for",
        agents_command,
        GROUP_DEPLOYMENT,
    )
    add(
        "tools", "The tools and skills of those agents", tools_command, GROUP_DEPLOYMENT
    )
    add(
        "workflow",
        "Run and schedule workflows; inspect, edit, pause, resume and cancel them",
        workflow_command,
        GROUP_DEPLOYMENT,
    )
    add(
        "memory",
        "What this app remembers: /memory | add <text> | forget <id>",
        memory_command,
        GROUP_DEPLOYMENT,
    )
    add(
        "browser",
        "Sites the policy's browser is signed in to: /browser | forget <site>",
        browser_command,
        GROUP_DEPLOYMENT,
    )
