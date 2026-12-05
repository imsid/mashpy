"""The built-in slash commands, run against a fake host client."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
import unittest
from unittest.mock import patch

from mash.cli.session import Repl, Target

if TYPE_CHECKING:
    from mash.cli.client import MashHostClient


class _FakeClient:
    def __init__(self) -> None:
        self.workflow_runs: list[dict[str, Any]] = []
        self.workflow_status_requests: list[dict[str, str]] = []
        self.workflow_cancels: list[dict[str, str]] = []
        self.cancel_status = "cancelled"
        self.workflow_run_extra: dict[str, Any] = {}
        self.session_runs: list[dict[str, Any]] = []
        self.session_events: list[dict[str, Any]] = []
        self.schedules: list[dict[str, Any]] = []
        self.schedule_requests: list[dict[str, Any]] = []
        self.schedule_changes: list[tuple[str, str]] = []
        # The REPL runs the workflows its host lists.
        self.host_workflows: list[str] = ["changelog"]
        self.feedback: list[dict[str, Any]] = []
        self.interactions: list[dict[str, Any]] = []
        self.workflow_result: dict[str, Any] = {"status": "ok"}

    def health(self):
        return {
            "deployment": {
                "agents": [{"agent_id": "primary", "metadata": {"display_name": "Primary"}}],
                "host": {
                    "host_id": "boot-1",
                    "agents": ["primary", "research"],
                    "workflows": [],
                },
            }
        }

    def list_agents(self):
        return [
            {"agent_id": "primary", "metadata": {"display_name": "Primary"}},
            {"agent_id": "research", "metadata": {"display_name": "Research"}},
        ]

    def get_host(self):
        return {
            "host_id": "boot-1",
            "agents": [
                {"agent_id": "primary", "metadata": {"display_name": "Primary"}},
                {"agent_id": "research", "metadata": {"display_name": "Research"}},
            ],
            "workflows": list(self.host_workflows),
        }

    def get_session(self, agent_id: str, session_id: str):
        return {
            "agent_id": agent_id,
            "session_id": session_id,
            "model": "claude-test",
            "max_steps": 8,
            "context_tokens": 12,
        }

    def list_sessions(self, agent_id: str):
        return [{"session_id": "s-1", "turn_count": 2, "context_tokens": 12, "agent_id": agent_id}]

    def get_history(self, agent_id: str, session_id: str, *, limit=None):
        del agent_id, session_id, limit
        return [{"user_message": "hello", "agent_response": "hi"}]

    def get_board(self, session_id: str):
        return {"session_id": session_id, "last_seq": 1}

    def get_board_entries(self, session_id: str, *, after=None, before=None, limit=None):
        del session_id, before, limit
        if after:
            return []
        return [{"seq": 1, "user_message": "hello", "agent_response": "hi"}]

    def list_workflows(self, *, host: str | None = None):
        workflows = [
            {
                "workflow_id": "changelog",
                "display_name": "changelog",
                "mode": "pipeline",
                "step_count": 1,
                "step_preview": [
                    {
                        "ordinal": 0,
                        "step_id": "scan",
                        "kind": "agent",
                        "agent_id": "worker",
                    }
                ],
            }
        ]
        if host is None:
            return workflows
        # Mirrors the server-side `?host=` filter on GET /v1/workflow.
        return [w for w in workflows if w["workflow_id"] in self.host_workflows]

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
    ):
        run = {
            "workflow_id": workflow_id,
            "dedup_key": dedup_key,
            "workflow_input": workflow_input,
            "app_id": app_id,
            "policy_id": policy_id,
        }
        # Only what a test sets, so the plain-run expectations stay short.
        if max_attempts != 1:
            run["max_attempts"] = max_attempts
        if origin_session_id is not None:
            run["origin_session_id"] = origin_session_id
        self.workflow_runs.append(run)
        return {
            "workflow_id": workflow_id,
            "run_id": "mw:host:changelog:abc",
            "status": "queued",
        }

    def list_session_runs(self, session_id: str, *, limit: int = 20):
        return list(self.session_runs)

    def schedule_workflow(self, workflow_id: str, **kw: Any):
        self.schedule_requests.append({"workflow_id": workflow_id, **kw})
        return {
            "schedule_id": "ms:host:changelog:abc",
            "workflow_id": workflow_id,
            "cron": kw["cron"],
            "until": kw.get("until"),
            "status": "active",
            "next_fire_at": None if kw.get("run_now") else 9000.0,
            "fires": 1 if kw.get("run_now") else 0,
        }

    def list_workflow_schedules(self, *, origin_session_id: str | None = None, limit: int = 50):
        return [
            s for s in self.schedules
            if origin_session_id is None or s.get("origin_session_id") == origin_session_id
        ]

    def get_workflow_schedule(self, schedule_id: str):
        return next(s for s in self.schedules if s["schedule_id"] == schedule_id)

    def edit_workflow_schedule(self, schedule_id: str, changes: dict[str, Any]):
        self.schedule_changes.append((schedule_id, changes))
        return {
            "schedule_id": schedule_id, "workflow_id": "changelog", "status": "active",
            "cron": changes.get("cron", "0 7 * * *"), "until": changes.get("until"),
            "next_fire_at": 9000.0, "fires": 2, "max_attempts": 1,
            "workflow_input": changes.get("input", {"topic": "x"}),
        }

    def change_workflow_schedule(self, schedule_id: str, action: str):
        self.schedule_changes.append((schedule_id, action))
        status = {"pause": "paused", "resume": "active", "cancel": "ended"}[action]
        return {
            "schedule_id": schedule_id,
            "status": status,
            "end_reason": "cancelled" if action == "cancel" else None,
            "next_fire_at": 9000.0 if action == "resume" else None,
        }

    def list_events(self, session_id: str, *, after_seq: int = 0, limit: int | None = None):
        return [e for e in self.session_events if e["seq"] > after_seq]

    def cancel_workflow_run(self, workflow_id: str, run_id: str):
        self.workflow_cancels.append({"workflow_id": workflow_id, "run_id": run_id})
        return {"workflow_id": workflow_id, "run_id": run_id, "status": self.cancel_status}

    def get_workflow_run(self, workflow_id: str, run_id: str):
        self.workflow_status_requests.append({"workflow_id": workflow_id, "run_id": run_id})
        return {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "dedup_key": "manual",
            "status": "completed",
            "created_at": 1.0,
            "started_at": 2.0,
            "finished_at": 3.0,
            "error": None,
            "result": {"digest": "ok"},
            **self.workflow_run_extra,
        }

    def list_session_requests(self, agent_id: str, session_id: str, **filters: Any):
        del agent_id, session_id, filters
        return []

    def submit_feedback(self, agent_id: str, **kwargs: Any):
        self.feedback.append({"agent_id": agent_id, **kwargs})
        return {"feedback": {"feedback_id": len(self.feedback)}}

    def get_request_status(self, agent_id: str, request_id: str):
        return {"request_id": request_id, "agent_id": agent_id, "status": "running"}

    def stream_request(self, agent_id: str, request_id: str):
        del agent_id
        yield {
            "event": "agent.trace",
            "data": {
                "event_type": "chat.end",
                "trace_id": "trace-1",
                "session_id": "s-1",
                "loop_index": 0,
                "created_at": 100.0,
                "payload": {
                    "duration_ms": 12,
                    "action_type": "response",
                    "assistant_text": "draft",
                    "tool_calls": [],
                    "attributes": {"gen_ai.usage.input_tokens": 2, "gen_ai.usage.output_tokens": 1},
                },
            },
        }
        yield {
            "event": "agent.trace",
            "data": {
                "event_type": "mash.step.end",
                "trace_id": "trace-1",
                "session_id": "s-1",
                "loop_index": 0,
                "created_at": 101.0,
                "payload": {
                    "duration_ms": 15,
                    "action_type": "response",
                    "tool_calls": [],
                },
            },
        }
        yield {
            "event": "request.completed",
            "data": {"session_id": "s-1", "response": {"text": "echo: hello"}},
        }

    def post_interaction(self, agent_id, request_id, *, interaction_id, response):
        self.interactions.append(
            {
                "agent_id": agent_id,
                "request_id": request_id,
                "interaction_id": interaction_id,
                "response": response,
            }
        )

    def stream_workflow_run(self, workflow_id: str, run_id: str):
        del run_id
        yield {
            "event": "step.started",
            "data": {
                "workflow_id": workflow_id,
                "run_id": "mw:host:changelog:abc",
                "step_id": "scan",
                "attempt": 1,
                "seq": 1,
                "payload": {},
            },
        }
        yield {
            "event": "step.completed",
            "data": {
                "workflow_id": workflow_id,
                "run_id": "mw:host:changelog:abc",
                "step_id": "scan",
                "attempt": 1,
                "seq": 2,
                "payload": {},
            },
        }
        yield {
            "event": "workflow.completed",
            "data": {
                "workflow_id": workflow_id,
                "run_id": "mw:host:changelog:abc",
                "status": "completed",
                "result": self.workflow_result,
            },
        }


def _run(shell: Repl, line: str) -> None:
    """Run one ``/command`` line to its end."""
    asyncio.run(shell.command_registry.execute(shell.context, line))


def _fake(shell: Repl) -> _FakeClient:
    """Recover the typed fake behind the shell's MashHostClient attribute."""
    return cast(_FakeClient, shell.client)


class DefaultCommandTests(unittest.TestCase):
    def _build_shell(self) -> Repl:
        return Repl(
            cast("MashHostClient", _FakeClient()),
            Target(api_base_url="http://localhost:8000", session_id="s-1", app_id="app-1", policy_id="p-1"),
        )

    def _build_host_shell(self, *, host_workflows: list[str] | None = None) -> Repl:
        client = _FakeClient()
        client.host_workflows = list(host_workflows or [])
        return Repl(
            cast("MashHostClient", client),
            Target(
                api_base_url="http://localhost:8000",
                session_id="s-1",
                app_id="app-1", policy_id="p-1",
            ),
        )

    def test_boots_with_the_built_in_commands(self) -> None:
        shell = self._build_shell()
        names = {command.name for command in shell.command_registry.list_commands()}
        self.assertEqual(
            names,
            {
                "new", "resume", "compact", "usage", "board", "copy",
                "retry", "trace",
                "agents", "tools", "workflow", "memory", "browser",
                "help", "keys", "feedback", "clear", "exit",
            },
        )

    def test_feedback_command_records_session_context(self) -> None:
        shell = self._build_host_shell()
        shell.context.last_request_id = "req-1"
        with patch.object(shell.context.renderer, "info") as info:
            _run(shell, "/feedback the trace output is hard to read"
            )
        self.assertEqual(len(_fake(shell).feedback), 1)
        recorded = _fake(shell).feedback[0]
        self.assertEqual(recorded["agent_id"], "companion")
        self.assertEqual(recorded["message"], "the trace output is hard to read")
        self.assertNotIn("host_id", recorded)
        self.assertEqual(recorded["session_id"], "s-1")
        self.assertEqual(recorded["request_id"], "req-1")
        self.assertIn("Feedback recorded", info.call_args.args[0])

    def test_feedback_command_requires_message(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "error") as error:
            _run(shell, "/feedback")
        self.assertEqual(_fake(shell).feedback, [])
        error.assert_called_once_with("Usage: /feedback <message>")

    def test_workflow_list_host_scoped_filters_attached(self) -> None:
        shell = self._build_host_shell(host_workflows=["changelog"])
        with patch.object(shell.context.renderer, "table") as table:
            _run(shell, "/workflow list")
        table.assert_called_once_with(
            ["Workflow ID", "Steps"],
            [["changelog", "scan (agent)"]],
        )

    def test_workflow_list_host_scoped_without_attached_workflows(self) -> None:
        shell = self._build_host_shell()
        with patch.object(shell.context.renderer, "warn") as warn:
            _run(shell, "/workflow list")
        warn.assert_called_once_with("The host has no workflows.")

    def test_workflow_run_host_scoped_refuses_unattached(self) -> None:
        shell = self._build_host_shell()
        with patch.object(shell.context.renderer, "error") as error:
            _run(shell, "/workflow run changelog manual")
        self.assertEqual(_fake(shell).workflow_runs, [])
        self.assertIn("is not one of the host's workflows", error.call_args.args[0])
        self.assertIn("'changelog'", error.call_args.args[0])

    def test_workflow_run_host_scoped_allows_attached(self) -> None:
        shell = self._build_host_shell(host_workflows=["changelog"])
        with patch.object(shell.context.renderer, "info") as info:
            _run(shell, "/workflow run changelog manual")
        self.assertEqual(
            _fake(shell).workflow_runs,
            [{"workflow_id": "changelog", "dedup_key": "manual", "workflow_input": None, "app_id": "app-1", "policy_id": "p-1"}],
        )
        lines = [call.args[0] for call in info.call_args_list]
        self.assertIn("Workflow status: completed", lines)

    def test_workflow_status_reads_a_run_the_host_does_not_list(self) -> None:
        # A composed run's workflow is on no host's list; its run still reads.
        shell = self._build_host_shell()
        run_id = "mw:host:composed-watch:abc"
        with patch.object(shell.context.renderer, "table"):
            _run(shell, f"/workflow status composed-watch {run_id}")
        self.assertEqual(
            _fake(shell).workflow_status_requests,
            [{"workflow_id": "composed-watch", "run_id": run_id}],
        )

    def test_workflow_status_host_scoped_allows_attached(self) -> None:
        shell = self._build_host_shell(host_workflows=["changelog"])
        run_id = "mw:host:changelog:abc"
        with patch.object(shell.context.renderer, "table"):
            _run(shell, f"/workflow status changelog {run_id}")
        self.assertEqual(
            _fake(shell).workflow_status_requests,
            [{"workflow_id": "changelog", "run_id": run_id}],
        )

    def test_workflow_command_lists_workflows(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "table") as table:
            _run(shell, "/workflow list")
        table.assert_called_once_with(
            ["Workflow ID", "Steps"],
            [["changelog", "scan (agent)"]],
        )

    def test_workflows_alias_is_not_registered(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "warn") as warn:
            _run(shell, "/workflows")
        warn.assert_called_once_with("Unknown command: /workflows. Try /help.")

    def test_workflow_run_starts_workflow(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "info") as info:
            _run(shell, "/workflow run changelog manual")
        self.assertEqual(
            _fake(shell).workflow_runs,
            [{"workflow_id": "changelog", "dedup_key": "manual", "workflow_input": None, "app_id": "app-1", "policy_id": "p-1"}],
        )
        lines = [call.args[0] for call in info.call_args_list]
        self.assertIn("Workflow: changelog", lines)
        self.assertIn("Run ID: mw:host:changelog:abc", lines)
        self.assertIn("Workflow step scan started", lines)
        self.assertIn("Workflow step scan completed", lines)
        self.assertIn("Workflow status: completed", lines)

    def test_workflow_run_no_follow_prints_the_run_and_returns(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "info") as info:
            _run(shell, "/workflow run changelog manual --no-follow --input {\"note\": \"--no-follow\"}")
        # A run the REPL doesn't follow reports back to its session.
        self.assertEqual(
            _fake(shell).workflow_runs,
            [{"workflow_id": "changelog", "dedup_key": "manual",
              "workflow_input": {"note": "--no-follow"}, "app_id": "app-1", "policy_id": "p-1",
              "origin_session_id": shell.context.session_id}],
        )
        self.assertEqual(
            [call.args[0] for call in info.call_args_list],
            ["Workflow: changelog", "Run ID: mw:host:changelog:abc", "Status: queued"],
        )

    def test_workflow_schedule_creates_a_schedule_that_reports_back(self) -> None:
        shell = self._build_shell()
        with patch("mash.cli.slash.deployment.time.time", return_value=1000.0), \
                patch.object(shell.context.renderer, "info") as info, \
                patch.object(shell.context.renderer, "muted") as muted:
            _run(
                shell,
                "/workflow schedule changelog --cron */10 * * * * --for 2h --now --attempts 3 "
                "--input {\"topic\": \"x\"}",
            )
        self.assertEqual(
            _fake(shell).schedule_requests,
            [{"workflow_id": "changelog", "cron": "*/10 * * * *", "until": 8200.0,
              "run_now": True, "dedup_key": None, "workflow_input": {"topic": "x"},
              "max_attempts": 3, "origin_session_id": shell.context.session_id,
              "app_id": "app-1", "policy_id": "p-1"}],
        )
        lines = [call.args[0] for call in info.call_args_list]
        self.assertEqual(lines[0], "Schedule ID: ms:host:changelog:abc")
        self.assertTrue(lines[1].startswith("Runs changelog at cron */10 * * * * (UTC) until "))
        self.assertEqual(lines[2], "The first run has started.")
        muted.assert_called_once()

    def test_workflow_schedule_takes_a_quoted_cron_and_a_key(self) -> None:
        shell = self._build_shell()
        shell.context.interactive = False
        with patch.object(shell.context.renderer, "info") as info:
            _run(shell, "/workflow schedule changelog --key daily --cron '0 7 * * 1-5'")
        request = _fake(shell).schedule_requests[0]
        self.assertEqual((request["cron"], request["until"], request["run_now"]), ("0 7 * * 1-5", None, False))
        self.assertEqual(request["dedup_key"], "daily")
        # One-shot: no conversation to report to.
        self.assertIsNone(request["origin_session_id"])
        self.assertEqual(info.call_args_list[-1].args[0], "Next run: 1970-01-01 02:30 UTC")

    def test_workflow_schedule_usage_errors_are_local(self) -> None:
        shell = self._build_shell()
        for line in (
            "/workflow schedule changelog",
            "/workflow schedule changelog --cron 0 7 *",
            "/workflow schedule changelog --cron 0 7 * * * --every 5m",
        ):
            with self.subTest(line=line), patch.object(shell.context.renderer, "error") as error:
                _run(shell, line)
                self.assertTrue(error.call_args.args[0].startswith("Usage: /workflow schedule"))
        with patch.object(shell.context.renderer, "error") as error:
            _run(shell, "/workflow schedule changelog --cron 0 7 * * * --for soon")
        error.assert_called_once_with("--for takes a duration like 300, 30s, 10m, 2h or 7d")
        self.assertEqual(_fake(shell).schedule_requests, [])

    def test_workflow_schedules_lists_every_schedule(self) -> None:
        shell = self._build_shell()
        _fake(shell).schedules = [
            {"schedule_id": "ms:1", "workflow_id": "changelog", "status": "paused",
             "failures": 3, "cron": "0 7 * * *", "next_fire_at": None, "fires": 4},
            {"schedule_id": "ms:0", "workflow_id": "changelog", "status": "ended",
             "end_reason": "done", "cron": "*/10 * * * *", "fires": 2},
        ]
        with patch.object(shell.context.renderer, "table") as table:
            _run(shell, "/workflow schedules")
        rows = table.call_args.args[1]
        self.assertEqual(rows[0], ["ms:1", "paused (3 failed runs)", "0 7 * * *", "", "4"])
        self.assertEqual(rows[1][1], "ended (done)")

    def test_workflow_pause_resume_and_cancel_take_a_schedule_id(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "info") as info:
            _run(shell, "/workflow pause ms:1")
            _run(shell, "/workflow resume ms:1")
            _run(shell, "/workflow cancel ms:1")
        self.assertEqual(
            _fake(shell).schedule_changes, [("ms:1", "pause"), ("ms:1", "resume"), ("ms:1", "cancel")]
        )
        lines = [call.args[0] for call in info.call_args_list]
        self.assertEqual(lines[0], "Schedule ms:1: paused")
        self.assertEqual(lines[1], "Schedule ms:1: active, next run 1970-01-01 02:30 UTC")
        self.assertEqual(lines[2], "Schedule ms:1: ended (cancelled)")
        self.assertEqual(_fake(shell).workflow_cancels, [])

    def test_workflow_edit_sends_only_the_fields_it_names(self) -> None:
        shell = self._build_shell()
        with patch("mash.cli.slash.deployment.time.time", return_value=1000.0), \
                patch.object(shell.context.renderer, "table") as table:
            _run(shell, "/workflow edit ms:1 --cron '30 8 * * *' --for 7d")
            _run(shell, "/workflow edit ms:1 --no-end --attempts 2 --input {\"topic\": \"y\"}")
        self.assertEqual(
            _fake(shell).schedule_changes,
            [
                ("ms:1", {"cron": "30 8 * * *", "until": 1000.0 + 7 * 86400}),
                ("ms:1", {"input": {"topic": "y"}, "until": None, "max_attempts": 2}),
            ],
        )
        rows = dict(table.call_args_list[-1].args[1])
        self.assertEqual(rows["input"], '{"topic": "y"}')

    def test_workflow_edit_usage_errors_are_local(self) -> None:
        shell = self._build_shell()
        for line in (
            "/workflow edit",
            "/workflow edit ms:1",
            "/workflow edit ms:1 --cron 0 7 *",
            "/workflow edit ms:1 --every 5m",
        ):
            with self.subTest(line=line), patch.object(shell.context.renderer, "error") as error:
                _run(shell, line)
                self.assertTrue(error.call_args.args[0].startswith("Usage: /workflow edit"))
        with patch.object(shell.context.renderer, "error") as error:
            _run(shell, "/workflow edit ms:1 --for 2h --no-end")
        error.assert_called_once_with("Pass --for or --no-end, not both")
        self.assertEqual(_fake(shell).schedule_changes, [])

    def test_workflow_status_of_a_schedule_shows_its_runs(self) -> None:
        shell = self._build_shell()
        _fake(shell).schedules = [
            {"schedule_id": "ms:1", "workflow_id": "changelog", "status": "active",
             "cron": "0 7 * * *", "next_fire_at": 9000.0, "fires": 1,
             "runs": [{"run_id": "mw:1-1", "status": "completed", "started_at": 1.0,
                       "finished_at": 2.0}],
             "last_output": {"notify": True}},
        ]
        with patch.object(shell.context.renderer, "table") as table, \
                patch.object(shell.context.renderer, "print") as print_:
            _run(shell, "/workflow status ms:1")
        fields = dict(table.call_args_list[0].args[1])
        self.assertEqual((fields["status"], fields["cron"]), ("active", "0 7 * * * (UTC)"))
        self.assertEqual(table.call_args_list[1].args[1][0][:2], ["mw:1-1", "completed"])
        self.assertIn('"notify"', print_.call_args.args[0])

    def test_workflow_run_followed_does_not_report_back(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "info"):
            _run(shell, "/workflow run changelog")
        self.assertNotIn("origin_session_id", _fake(shell).workflow_runs[0])

    def test_workflow_run_one_shot_does_not_report_back(self) -> None:
        shell = self._build_shell()
        shell.context.interactive = False
        with patch.object(shell.context.renderer, "info"), \
                patch.object(shell.context.renderer, "muted") as muted:
            _run(shell, "/workflow run changelog --no-follow")
        self.assertNotIn("origin_session_id", _fake(shell).workflow_runs[0])
        muted.assert_not_called()

    def test_workflow_cancel_cancels_the_run(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "info") as info:
            _run(shell, "/workflow cancel changelog run-1")
        self.assertEqual(
            _fake(shell).workflow_cancels, [{"workflow_id": "changelog", "run_id": "run-1"}]
        )
        info.assert_called_once_with("Cancelled run run-1")

    def test_workflow_cancel_of_a_running_run_says_it_stops_at_the_next_step(self) -> None:
        shell = self._build_shell()
        _fake(shell).cancel_status = "running"
        with patch.object(shell.context.renderer, "info") as info:
            _run(shell, "/workflow cancel changelog run-1")
        info.assert_called_once_with("Cancelling run run-1: it stops at its next step")

    def test_workflow_cancel_of_an_ended_run_warns(self) -> None:
        shell = self._build_shell()
        _fake(shell).cancel_status = "completed"
        with patch.object(shell.context.renderer, "warn") as warn:
            _run(shell, "/workflow cancel changelog run-1")
        warn.assert_called_once_with("Run run-1 had already ended (completed)")

    def test_workflow_run_renders_its_result(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "markdown") as markdown:
            _run(shell, "/workflow run changelog")
        markdown.assert_called_once()
        self.assertIn('"status": "ok"', markdown.call_args.args[0])

    def test_workflow_run_forwards_input_json(self) -> None:
        shell = self._build_shell()
        _run(shell, "/workflow run changelog manual --input '{\"x\":1}'",
        )
        self.assertEqual(
            _fake(shell).workflow_runs,
            [
                {
                    "workflow_id": "changelog",
                    "dedup_key": "manual",
                    "workflow_input": {"x": 1},
                    "app_id": "app-1", "policy_id": "p-1",
                }
            ],
        )

    def test_workflow_run_rejects_invalid_input_json_locally(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "error") as error:
            _run(shell, "/workflow run changelog --input '{bad}'")
        self.assertEqual(_fake(shell).workflow_runs, [])
        self.assertIn("Workflow input must be valid JSON", error.call_args.args[0])

    def test_workflow_run_rejects_non_object_input_json_locally(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "error") as error:
            _run(shell, "/workflow run changelog --input '[1]'")
        self.assertEqual(_fake(shell).workflow_runs, [])
        error.assert_called_once_with("Workflow input must be a JSON object")

    def test_workflow_status_fetches_run(self) -> None:
        shell = self._build_shell()
        run_id = "mw:host:changelog:abc"
        with patch.object(shell.context.renderer, "table") as table, patch.object(
            shell.context.renderer,
            "print",
        ) as print_:
            _run(shell, f"/workflow status changelog {run_id}")
        self.assertEqual(
            _fake(shell).workflow_status_requests,
            [{"workflow_id": "changelog", "run_id": run_id}],
        )
        rows = table.call_args.args[1]
        self.assertIn(["status", "completed"], rows)
        self.assertIn('"digest"', print_.call_args.args[0])

    def test_workflow_status_of_a_scheduled_run_names_its_schedule(self) -> None:
        shell = self._build_shell()
        _fake(shell).workflow_run_extra = {
            "schedule_id": "ms:1",
            "steps": [
                {"step_id": "check", "kind": "agent", "status": "completed", "attempt": 2},
            ],
        }
        with patch.object(shell.context.renderer, "table") as table, \
                patch.object(shell.context.renderer, "print"):
            _run(shell, "/workflow status changelog run-1")
        fields = dict(table.call_args_list[0].args[1])
        self.assertEqual(fields["schedule_id"], "ms:1")
        self.assertEqual(table.call_args_list[1].args[1], [["check", "agent", "completed", "2"]])

    def test_workflow_runs_lists_the_conversations_schedules_and_runs(self) -> None:
        shell = self._build_shell()
        _fake(shell).schedules = [
            {"schedule_id": "ms:1", "workflow_id": "changelog", "status": "active",
             "cron": "0 7 * * *", "next_fire_at": 9000.0, "fires": 1,
             "origin_session_id": shell.context.session_id},
            {"schedule_id": "ms:other", "workflow_id": "changelog", "status": "active",
             "cron": "0 7 * * *", "origin_session_id": "elsewhere"},
        ]
        _fake(shell).session_runs = [
            {"run_id": "r-1", "workflow_id": "changelog", "status": "completed",
             "schedule_id": "ms:1", "finished_at": 900.0},
            {"run_id": "r-0", "workflow_id": "composed-watch", "status": "cancelled",
             "finished_at": 800.0},
        ]
        with patch.object(shell.context.renderer, "table") as table:
            _run(shell, "/workflow runs")
        schedules, runs = (call.args[1] for call in table.call_args_list)
        self.assertEqual([row[0] for row in schedules], ["ms:1"])
        self.assertEqual(runs[0][:4], ["r-1", "changelog", "completed", "ms:1"])
        self.assertEqual(runs[1][:4], ["r-0", "composed-watch", "cancelled", "once"])
        self.assertTrue(runs[1][4])

    def test_workflow_runs_without_runs_says_so(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "warn") as warn:
            _run(shell, "/workflow runs")
        warn.assert_called_once_with(
            "This conversation hasn't started any workflow runs or schedules."
        )

    def test_workflow_runs_prints_each_new_report_once(self) -> None:
        shell = self._build_shell()
        exit_line = "Workflow 'changelog' run r-1 ended: completed. Output: {\"rows\": 12}"
        _fake(shell).session_events = [
            {"seq": 1, "source": "user", "status": "completed", "event_id": "e-1",
             "message": "hi", "response": {"text": "hello"}},
            {"seq": 2, "source": "workflow", "status": "completed", "event_id": "run:r-1:exit",
             "message": exit_line, "response": {"text": "Imported 12 rows."}},
            {"seq": 3, "source": "workflow", "status": "running", "event_id": "run:r-2:exit",
             "message": "Workflow 'changelog' run r-2 ended: completed. Output: {}"},
        ]
        with patch.object(shell.context.renderer, "warn"), \
                patch.object(shell.context.renderer, "muted") as muted, \
                patch.object(shell.context.renderer, "markdown") as markdown:
            _run(shell, "/workflow runs")
        muted.assert_called_once_with("Workflow 'changelog' run r-1 ended: completed.")
        markdown.assert_called_once_with("Imported 12 rows.")
        self.assertEqual(shell.reports_seen_seq, 2)

        # The report being written shows once it closes; the first doesn't again.
        _fake(shell).session_events[2].update(status="completed", response={"text": "Nothing new."})
        with patch.object(shell.context.renderer, "warn"), \
                patch.object(shell.context.renderer, "muted"), \
                patch.object(shell.context.renderer, "markdown") as markdown:
            _run(shell, "/workflow runs")
        markdown.assert_called_once_with("Nothing new.")
        self.assertEqual(shell.reports_seen_seq, 3)

    def test_workflow_runs_says_when_a_report_failed(self) -> None:
        shell = self._build_shell()
        _fake(shell).session_events = [
            {"seq": 1, "source": "workflow", "status": "failed", "event_id": "run:r-1:exit",
             "message": "Workflow 'changelog' run r-1 ended: failed.", "response": None,
             "error": {"message": "model unavailable"}},
        ]
        with patch.object(shell.context.renderer, "warn") as warn, \
                patch.object(shell.context.renderer, "muted"):
            _run(shell, "/workflow runs")
        warn.assert_called_with("The companion couldn't write this report: model unavailable")

    def test_workflow_run_usage_error_is_local(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "error") as error:
            _run(shell, "/workflow run")
        error.assert_called_once_with(
            "Usage: /workflow run <workflow_id> \\[dedup_key] "
            "[--attempts N] [--no-follow] [--input JSON_OBJECT]"
        )
        self.assertEqual(_fake(shell).workflow_runs, [])

    def test_workflow_unknown_subcommand_usage_error_is_local(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "error") as error:
            _run(shell, "/workflow nope")
        error.assert_called_once_with(
            "Usage: /workflow \\[list|run|schedule|schedules|edit|runs|status|pause|resume|cancel] ..."
        )

    def test_workflow_without_subcommand_lists_workflows(self) -> None:
        shell = self._build_shell()
        with patch.object(shell.context.renderer, "table") as table:
            _run(shell, "/workflow")
        table.assert_called_once_with(
            ["Workflow ID", "Steps"],
            [["changelog", "scan (agent)"]],
        )



class WorkflowResultRenderingTests(unittest.TestCase):
    """Tests for completed workflow result rendering."""

    def _build_shell(self) -> Repl:
        return Repl(
            cast("MashHostClient", _FakeClient()),
            Target(api_base_url="http://localhost:8000", session_id="s-1", app_id="app-1", policy_id="p-1"),
        )

    def test_result_renders_as_json_code_block_by_default(self) -> None:
        shell = self._build_shell()
        _fake(shell).workflow_result = {"digest": "hello world", "score": 0.9}
        rendered: list[str] = []
        with patch.object(shell.context.renderer, "markdown", side_effect=rendered.append):
            _run(shell, "/workflow run changelog manual")
        self.assertEqual(len(rendered), 1)
        json_block = rendered[0]
        self.assertIn("```json", json_block)
        self.assertIn('"digest": "hello world"', json_block)
        self.assertIn('"score": 0.9', json_block)

    def test_registered_renderer_called_instead_of_default(self) -> None:
        shell = self._build_shell()
        _fake(shell).workflow_result = {"summary": "digest ready"}
        calls: list[dict[str, Any]] = []

        def my_renderer(data: dict[str, Any]) -> None:
            calls.append(data)

        shell.register_workflow_result_renderer("changelog", my_renderer)
        rendered: list[str] = []
        with patch.object(shell.context.renderer, "markdown", side_effect=rendered.append):
            _run(shell, "/workflow run changelog manual")
        self.assertEqual(calls, [{"summary": "digest ready"}])
        self.assertEqual(len(rendered), 0)

    def test_registered_renderer_for_other_workflow_not_called(self) -> None:
        shell = self._build_shell()
        _fake(shell).workflow_result = {"x": 1}
        calls: list[tuple] = []

        shell.register_workflow_result_renderer(
            "other-workflow", lambda data: calls.append((data,))
        )
        rendered: list[str] = []
        with patch.object(shell.context.renderer, "markdown", side_effect=rendered.append):
            _run(shell, "/workflow run changelog manual")
        self.assertEqual(calls, [])
        self.assertEqual(len(rendered), 1)
        self.assertIn("```json", rendered[0])
