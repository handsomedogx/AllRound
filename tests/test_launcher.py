"""Check the single workstation's launch paths without opening a browser or server."""

import sys
from functools import partial
from unittest.mock import Mock

import pytest

from allround.config import BASE_URL, ModelConfig, Settings


@pytest.fixture
def launcher(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    import run

    monkeypatch.setattr(sys, "argv", ["run.py"])
    monkeypatch.setattr(Settings, "load", partial(Settings.load, root=tmp_path))
    profile = ModelConfig("https://vision.example.invalid/v1", "vision", "dummy")
    monkeypatch.setattr(ModelConfig, "load", Mock(return_value=profile))
    monkeypatch.setattr(run, "status", Mock(return_value=None))
    monkeypatch.setattr(run, "show_companion", Mock())
    monkeypatch.setattr(run, "serve", Mock())
    monkeypatch.setattr(run, "webbrowser", Mock())
    return run


@pytest.fixture
def cli(launcher, monkeypatch):
    ready = {"mode": "live", "ready": True, "needs_setup": False}
    monkeypatch.setattr(launcher, "start", Mock(return_value=ready))
    return launcher


@pytest.mark.parametrize("args", [[], ["start"], ["--live"], ["--no-ui"], ["serve"]])
@pytest.mark.parametrize("configured", [True, False])
def test_launch_always_uses_live_workstation(cli, args, configured):
    if not configured:
        ModelConfig.load.return_value = ModelConfig()
        cli.start.return_value = {"mode": "live", "ready": False, "needs_setup": True}
    sys.argv.extend(args)
    cli.main()
    action = cli.serve if "serve" in args else cli.start
    action.assert_called_once()
    settings = action.call_args.args[0]
    assert settings.live
    assert settings.model == ("vision" if configured else "")


@pytest.mark.parametrize("show_ui", [True, False])
def test_first_launch_opens_configuration_only_with_ui(launcher, tmp_path, show_ui):
    current = {"mode": "live", "ready": False, "needs_setup": True}
    launcher.start(Settings(live=True, data_root=tmp_path), current, show_ui)
    if show_ui:
        launcher.webbrowser.open.assert_called_once_with(BASE_URL + "/#model")
    else:
        launcher.webbrowser.open.assert_not_called()
        launcher.show_companion.assert_not_called()


@pytest.mark.parametrize("flag", ["--console", "--settings", "--configure"])
@pytest.mark.parametrize("running", [True, False])
def test_pages_direct_unconfigured_workstation_to_model(cli, flag, running):
    ModelConfig.load.return_value = ModelConfig()
    waiting = {"mode": "live", "ready": False, "needs_setup": True}
    cli.status.return_value = waiting if running else None
    cli.start.return_value = waiting
    sys.argv.append(flag)
    cli.main()
    if running:
        cli.start.assert_not_called()
    else:
        assert cli.start.call_args.args[0].live
    cli.webbrowser.open.assert_called_once_with(BASE_URL + "/#model")


def test_local_flag_is_not_available(cli):
    sys.argv.append("--local")
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    cli.start.assert_not_called()


def test_unreadable_profile_opens_setup_without_overwriting_it(cli, monkeypatch):
    ModelConfig.load.side_effect = OSError("private detail")
    save = Mock()
    monkeypatch.setattr(ModelConfig, "save", save)
    cli.start.return_value = {"mode": "live", "ready": False, "needs_setup": True}
    sys.argv.append("--configure")
    cli.main()
    assert cli.start.call_args.args[0].needs_setup
    cli.webbrowser.open.assert_called_once_with(BASE_URL + "/#model")
    save.assert_not_called()


def test_upgrade_does_not_interrupt_old_workstation_tasks(launcher, monkeypatch):
    launcher.status.return_value = {"mode": "local", "ready": True}
    stop = Mock(side_effect=RuntimeError("busy"))
    monkeypatch.setattr(launcher, "stop", stop)
    with pytest.raises(RuntimeError, match="busy"):
        launcher.main()
    stop.assert_called_once_with("local", only_if_idle=True)
    launcher.show_companion.assert_not_called()
