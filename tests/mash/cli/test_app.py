"""``App``: an app's own client, built from the ``mash`` command line."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from mash.cli import App, Command
from mash.cli import app as cli_main
from mash.cli.config import CLIConfig


@pytest.fixture(autouse=True)
def _clean_env(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    for name in (
        "MASH_API_BASE_URL",
        "MASH_API_KEY",
        "MASH_APP_ID",
        "MASH_POLICY_ID",
        "FUDGE_API_BASE_URL",
        "FUDGE_APP_ID",
        "FUDGE_POLICY_ID",
    ):
        monkeypatch.delenv(name, raising=False)


def _main(app: App, argv: list[str], saved: CLIConfig | None = None):
    client, shell = MagicMock(), MagicMock()
    with (
        patch.object(cli_main, "MashHostClient", return_value=client) as made,
        patch.object(cli_main, "load_config", return_value=saved),
        patch.object(cli_main, "Repl", shell),
    ):
        code = app.main(argv)
    return code, shell, made


def test_an_app_opens_its_repl_on_its_own_target_identity_and_look() -> None:
    hello = Command(name="hello", help="Say hello", handler=lambda ctx, args: None)
    app = App(
        name="fudge",
        default_base_url="http://127.0.0.1:8001",
        default_app=lambda: "fudge-app",
        default_policy="fudge-policy",
        theme={"accent": "green"},
        commands=[hello],
        workflow_renderers={"export": print},
    )
    code, shell, made = _main(app, [])
    assert code == 0
    assert made.call_args.args == ("http://127.0.0.1:8001",)
    target = shell.call_args.args[1]
    assert (target.agent_id, target.app_id, target.policy_id) == (
        "companion",
        "fudge-app",
        "fudge-policy",
    )
    assert shell.call_args.kwargs == {
        "debug": False,
        "app_name": "fudge",
        "theme": {"accent": "green"},
        "new_session": app.new_session,
        "list_sessions": app.session_ids,
    }
    shell.return_value.command_registry.register.assert_called_once_with(hello)
    shell.return_value.register_workflow_result_renderer.assert_called_once_with(
        "export", print
    )


def test_a_connection_saved_for_another_deployment_is_not_used() -> None:
    app = App(
        name="fudge", default_base_url="http://127.0.0.1:8001"
    )
    other = CLIConfig(
        api_base_url="http://127.0.0.1:8000",
        api_key="k",
        app_id="app-1",
        policy_id="p-1",
    )
    code, shell, made = _main(app, ["repl"], other)
    assert code == 1  # no app or policy: the saved ones belong to the other deployment
    assert made.call_args.kwargs == {"api_key": None}
    same = CLIConfig(
        api_base_url="http://127.0.0.1:8001/",
        api_key="k",
        app_id="app-1",
        policy_id="p-1",
    )
    code, shell, made = _main(app, ["repl"], same)
    assert code == 0
    assert made.call_args.kwargs == {"api_key": "k"}
    target = shell.call_args.args[1]
    assert (target.agent_id, target.app_id, target.policy_id) == (
        "companion",
        "app-1",
        "p-1",
    )


def test_the_apps_environment_prefix_wins_over_mash(monkeypatch) -> None:
    app = App(name="fudge", env_prefix="FUDGE")
    monkeypatch.setenv("MASH_API_BASE_URL", "http://mash:8000")
    monkeypatch.setenv("FUDGE_API_BASE_URL", "http://fudge:8001")
    monkeypatch.setenv("MASH_APP_ID", "app-mash")
    monkeypatch.setenv("MASH_POLICY_ID", "p-mash")
    monkeypatch.setenv("FUDGE_POLICY_ID", "p-fudge")
    code, shell, made = _main(app, ["repl"])
    assert code == 0
    assert made.call_args.args == ("http://fudge:8001",)
    target = shell.call_args.args[1]
    assert (target.app_id, target.policy_id) == ("app-mash", "p-fudge")


def test_an_app_has_no_operator_commands_and_mash_does(capsys) -> None:
    app = App(name="fudge")
    for command in (["host", "serve"], ["sandbox", "ls"], ["policy", "get", "p"]):
        with pytest.raises(SystemExit):
            cli_main.build_parser(app).parse_args(command)
    capsys.readouterr()
    assert cli_main.build_parser().parse_args(["policy", "get", "p"]).command == "policy"
    # No command defines a host: the deploy is the host.
    with pytest.raises(SystemExit):
        cli_main.build_parser().parse_args(["compose", "--host", "x"])
    capsys.readouterr()
    assert cli_main.build_parser(app).prog == "fudge"


def test_an_app_opens_the_repl_on_the_hosts_companion() -> None:
    app = App(
        name="fudge",
        default_base_url="http://localhost:8001",
        default_app="sam",
        default_policy="p-1",
    )
    code, shell, _ = _main(app, [])
    assert code == 0
    assert shell.call_args.args[1].agent_id == "companion"


def test_the_app_makes_the_id_of_each_session_the_cli_starts() -> None:
    made: list[str] = []

    def new_session() -> str:
        made.append(f"fudge:{len(made) + 1}")
        return made[-1]

    app = App(
        name="fudge",
        default_base_url="http://localhost:8001",
        default_app="sam",
        default_policy="p-1",
        new_session=new_session,
    )
    _, shell, _ = _main(app, [])
    assert shell.call_args.args[1].session_id == "fudge:1"
    assert not shell.call_args.args[1].resumed
    assert shell.call_args.kwargs["new_session"] is new_session

    with patch.object(cli_main, "run_once", MagicMock(return_value=0)) as once:
        _main(app, ["run", "hi"])
    assert once.call_args.kwargs["session_id"] == "fudge:2"

    # A session the user names is not a new one.
    _, shell, _ = _main(app, ["repl", "--session-id", "s-9"])
    assert shell.call_args.args[1].session_id == "s-9"
    assert made == ["fudge:1", "fudge:2"]


def test_the_cli_lists_only_the_sessions_the_app_names() -> None:
    app = App(
        name="fudge",
        default_base_url="http://localhost:8001",
        default_app="sam",
        default_policy="p-1",
        list_sessions=lambda: ["s-mine"],
    )
    client, shell = MagicMock(), MagicMock()
    client.list_sessions.return_value = [{"session_id": "s-mine", "first_message": "hi"}]
    with (
        patch.object(cli_main, "MashHostClient", return_value=client),
        patch.object(cli_main, "load_config", return_value=None),
        patch.object(cli_main, "Repl", shell),
        patch.object(cli_main, "run_once", MagicMock(return_value=0)),
    ):
        assert app.main(["repl", "--continue"]) == 0
        assert app.main(["run", "--continue", "hi"]) == 0
        assert app.main(["sessions"]) == 0
    assert shell.call_args.args[1].session_id == "s-mine"
    assert [c.kwargs["session_ids"] for c in client.list_sessions.call_args_list] == [
        ["s-mine"], ["s-mine"], ["s-mine"]
    ]
    assert shell.call_args.kwargs["list_sessions"]() == ["s-mine"]


def test_no_session_starts_when_the_app_cannot_make_one(capsys) -> None:
    def new_session() -> str:
        raise RuntimeError("database is down")

    app = App(
        name="fudge",
        default_base_url="http://localhost:8001",
        default_app="sam",
        default_policy="p-1",
        new_session=new_session,
    )
    code, shell, _ = _main(app, [])
    assert code == 1
    shell.assert_not_called()
    assert "database is down" in capsys.readouterr().out


@pytest.mark.parametrize("override", ["flag", "env"])
def test_a_url_override_does_not_reuse_another_deployments_credentials(
    override, monkeypatch
) -> None:
    app = App(name="fudge", default_app="sam", default_policy="p-1")
    args = ["repl"]
    if override == "flag":
        args += ["--api-base-url", "http://new:8000"]
    else:
        monkeypatch.setenv("MASH_API_BASE_URL", "http://new:8000")
    saved = CLIConfig(
        api_base_url="http://old:8000", api_key="old-key", app_id="old-app", policy_id="old-p"
    )
    code, shell, made = _main(app, args, saved)
    assert code == 0
    assert made.call_args.kwargs == {"api_key": None}
    assert (shell.call_args.args[1].app_id, shell.call_args.args[1].policy_id) == ("sam", "p-1")


def test_connect_uses_the_apps_identity_and_does_not_copy_a_foreign_one() -> None:
    app = App(
        name="fudge",
        default_base_url="http://new:8000",
        default_app=lambda: "sam",
        default_policy="p-1",
    )
    saved = CLIConfig(
        api_base_url="http://old:8000", api_key="old-key", app_id="old-app", policy_id="old-p"
    )
    with patch.object(cli_main, "save_config") as save:
        code, _, _ = _main(app, ["connect"], saved)
    assert code == 0
    config = save.call_args.args[0]
    assert (config.api_base_url, config.api_key, config.app_id, config.policy_id) == (
        "http://new:8000",
        None,
        "sam",
        "p-1",
    )


def test_explicit_flags_override_app_defaults_and_environment(monkeypatch) -> None:
    monkeypatch.setenv("FUDGE_APP_ID", "env-app")
    monkeypatch.setenv("FUDGE_POLICY_ID", "env-policy")
    monkeypatch.setenv("FUDGE_API_KEY", "env-key")
    app = App(
        name="fudge",
        default_base_url="http://default:8000",
        default_app="default-app",
        default_policy="default-policy",
        env_prefix="FUDGE",
    )
    code, shell, made = _main(
        app,
        [
            "repl",
            "--app-id",
            "flag-app",
            "--policy-id",
            "flag-policy",
            "--api-key",
            "flag-key",
        ],
    )
    assert code == 0
    assert made.call_args.kwargs == {"api_key": "flag-key"}
    target = shell.call_args.args[1]
    assert (target.agent_id, target.app_id, target.policy_id) == (
        "companion",
        "flag-app",
        "flag-policy",
    )


def test_a_default_key_goes_only_to_the_default_url() -> None:
    app = App(
        name="ask-exa",
        default_base_url="https://api.example.com/cli/exa.ai/",
        default_api_key="pk_public",
        default_app="exa.ai",
        default_policy="public",
    )
    _, _, made = _main(app, [])
    assert made.call_args.kwargs["api_key"] == "pk_public"
    _, _, made = _main(app, ["repl", "--api-base-url", "http://elsewhere:8000"])
    assert made.call_args.kwargs["api_key"] is None
    _, _, made = _main(app, ["repl", "--api-key", "mine"])
    assert made.call_args.kwargs["api_key"] == "mine"


def test_an_app_can_leave_the_mash_environment_alone(tmp_path, monkeypatch) -> None:
    app = App(
        name="ask-exa",
        env_prefix="ASK_EXA",
        default_base_url="https://api.example.com",
        default_api_key="pk_public",
        default_app="exa.ai",
        default_policy="public",
        mash_env=False,
    )
    monkeypatch.setenv("MASH_API_KEY", "a-mash-developers-key")
    monkeypatch.setenv("MASH_API_BASE_URL", "http://mash:8000")
    monkeypatch.setenv("MASH_APP_ID", "mash-app")
    # The nearest .env isn't read either.
    (tmp_path / ".env").write_text("ASK_EXA_API_KEY=from-a-project\n", encoding="utf-8")
    monkeypatch.delenv("ASK_EXA_API_KEY", raising=False)
    _, shell, made = _main(app, [])
    assert made.call_args.args == ("https://api.example.com",)
    assert made.call_args.kwargs["api_key"] == "pk_public"
    assert shell.call_args.args[1].app_id == "exa.ai"
    # Its own variables still count.
    monkeypatch.setenv("ASK_EXA_API_KEY", "own")
    _, _, made = _main(app, [])
    assert made.call_args.kwargs["api_key"] == "own"


def test_an_app_chooses_its_built_in_commands(capsys) -> None:
    from mash.cli.session import Target

    demo = Command(name="browser", help="The app's own", handler=lambda ctx, args: None)
    app = App(name="ask-exa", builtin_commands=("run", "new", "resume"), commands=[demo])
    parser = cli_main.build_parser(app)
    assert parser.parse_args(["run", "hi"]).command == "run"
    assert parser.parse_args(["repl"]).command == "repl"
    for command in ("workflow", "agents", "browse", "connect", "status"):
        with pytest.raises(SystemExit):
            parser.parse_args([command])
    capsys.readouterr()
    assert "workflow" not in parser.format_help()

    target = Target(api_base_url="x", session_id="s", app_id="a", policy_id="p")
    repl = cli_main._build_repl(app, MagicMock(), target)
    names = {command.name for command in repl.command_registry.list_commands()}
    # A name the app left out is free for its own command.
    assert names == {"new", "resume", "help", "exit", "browser"}
    # Its menu doesn't offer the built-in's arguments.
    assert repl._argument_menu("browser", []) == []
    everything = cli_main._build_repl(App(name="fudge"), MagicMock(), target)
    assert {"workflow", "browser", "agents"} <= {
        command.name for command in everything.command_registry.list_commands()
    }
    assert [word for word, _ in everything._argument_menu("browser", [])] == ["forget"]
