"""Tests for setup_local_models.LocalLLMSetup.

Every assertion below is derived from the behaviour that
``setup_local_models.py`` actually implements: the real constructor
defaults, the one ``subprocess.Popen`` call in ``start_services``, the
20-iteration polling loop, the filter rules in ``scan_models`` and
the exact strings printed on the "already running" path.

Nothing here touches the network or spawns a process: ``subprocess.run``
and ``subprocess.Popen`` are patched on the ``subprocess`` module object
that ``setup_local_models`` itself looks its attributes up on, and the
loop is driven by patching ``time.sleep``.
"""

from __future__ import annotations

import runpy
import subprocess
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

import setup_local_models
from setup_local_models import LocalLLMSetup


def _record_sleeps(monkeypatch, into: list) -> None:
    """Record this thread's sleeps. A loop another test left running still sleeps, or it would spin and fill the memory."""
    real, me = time.sleep, threading.get_ident()
    monkeypatch.setattr(time, "sleep", lambda s: into.append(s) if threading.get_ident() == me else real(s))


@pytest.fixture
def setup_obj(tmp_path):
    """A fresh instance whose repo_path points inside tmp_path."""
    obj = LocalLLMSetup()
    obj.repo_path = tmp_path
    return obj


def completed(returncode=0, stdout=""):
    return mock.Mock(returncode=returncode, stdout=stdout, stderr="")


def make_venv_python(repo_path):
    """Create the ``.venv/bin/python`` path start_services requires."""
    python = repo_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("")
    return python


# ---------------------------------------------------------------- defaults


def test_constructor_defaults_on_a_fresh_instance(monkeypatch, tmp_path):
    """The real defaults: cwd repo, no models path, empty list/dict."""
    monkeypatch.chdir(tmp_path)
    obj = LocalLLMSetup()
    assert obj.repo_path == Path.cwd()
    assert obj.models_path is None
    assert obj.local_models == []
    assert obj.config == {}


def test_constructor_sets_exactly_these_four_fields():
    """No hidden extra state is created by __init__."""
    obj = LocalLLMSetup()
    assert sorted(vars(obj)) == [
        "config",
        "local_models",
        "models_path",
        "repo_path",
    ]


# ------------------------------------------------------------- scan_models


def test_scan_models_is_a_no_op_without_models_path():
    obj = LocalLLMSetup()
    assert obj.models_path is None
    assert obj.scan_models() is None
    assert obj.local_models == []


def test_scan_models_collects_only_matching_dirs_as_paths(tmp_path):
    """Only dirs holding a model marker/config/model dir are collected."""
    (tmp_path / "good-safetensors").mkdir()
    (tmp_path / "good-safetensors" / "model.safetensors").write_text("x")
    (tmp_path / "good-gguf").mkdir()
    (tmp_path / "good-gguf" / "model.gguf").write_text("x")
    (tmp_path / "good-config").mkdir()
    (tmp_path / "good-config" / "config.json").write_text("{}")
    (tmp_path / "good-modeldir").mkdir()
    (tmp_path / "good-modeldir" / "model").mkdir()

    obj = LocalLLMSetup()
    obj.models_path = tmp_path
    assert obj.scan_models() is None

    names = [m.name for m in obj.local_models]
    assert sorted(names) == [
        "good-config",
        "good-gguf",
        "good-modeldir",
        "good-safetensors",
    ]
    assert all(isinstance(m, Path) for m in obj.local_models)
    assert all(m.parent == tmp_path for m in obj.local_models)


def test_scan_models_skips_dot_dirs_files_and_empty_dirs(tmp_path):
    """iterdir + is_dir + not startswith('.') + marker filter."""
    (tmp_path / ".hidden-model").mkdir()
    (tmp_path / ".hidden-model" / "model.safetensors").write_text("x")
    (tmp_path / "plain-file").write_text("x")
    (tmp_path / "empty-dir").mkdir()

    obj = LocalLLMSetup()
    obj.models_path = tmp_path
    obj.scan_models()
    assert obj.local_models == []


def test_scan_models_appends_across_repeated_calls(tmp_path):
    """scan_models never clears local_models, so calls accumulate."""
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / "config.json").write_text("{}")

    obj = LocalLLMSetup()
    obj.models_path = tmp_path
    obj.scan_models()
    obj.scan_models()
    assert len(obj.local_models) == 2


# -------------------------------------------------------- start_services


def test_start_services_without_venv_returns_false_and_no_popen(setup_obj, capsys):
    with mock.patch.object(subprocess, "Popen") as popen:
        assert setup_obj.start_services() is False
    popen.assert_not_called()
    out = capsys.readouterr().out
    assert "❌ Virtual environment not found!" in out
    assert "   Run: python3 -m venv .venv" in out


def test_start_services_reports_ready_after_one_health_call(setup_obj, capsys):
    make_venv_python(setup_obj.repo_path)
    with mock.patch.object(subprocess, "Popen") as popen, \
            mock.patch.object(subprocess, "run", return_value=completed()) as run:
        assert setup_obj.start_services() is True

    # exactly one Popen call, and one health probe that succeeded
    assert popen.call_count == 1
    assert run.call_count == 1

    argv = popen.call_args.args[0]
    assert argv == [
        str(setup_obj.repo_path / ".venv/bin/python"),
        "-m",
        "uvicorn",
        "proxy:app",
        "--port",
        "8000",
    ]
    assert popen.call_args.kwargs["cwd"] == str(setup_obj.repo_path)
    assert popen.call_args.kwargs["stdout"] == subprocess.DEVNULL
    assert popen.call_args.kwargs["stderr"] == subprocess.DEVNULL
    assert run.call_args.kwargs["timeout"] == 1

    out = capsys.readouterr().out
    assert "✅ Proxy is ready!" in out
    assert "took too long" not in out


def test_start_services_times_out_after_20_probes(setup_obj, monkeypatch, capsys):
    """The loop is `for i in range(20)` -> 20 probes, 20 sleeps of 0.5."""
    make_venv_python(setup_obj.repo_path)
    sleeps = []
    _record_sleeps(monkeypatch, sleeps)

    with mock.patch.object(subprocess, "Popen") as popen, \
            mock.patch.object(subprocess, "run", side_effect=OSError("down")) as run:
        assert setup_obj.start_services() is False

    assert popen.call_count == 1
    assert run.call_count == 20
    assert sleeps == [0.5] * 20

    out = capsys.readouterr().out
    assert "⚠️  Proxy took too long to start. Check logs with: tail -f /tmp/proxy.log" in out


def test_start_services_reports_error_when_popen_raises(setup_obj, capsys):
    make_venv_python(setup_obj.repo_path)
    with mock.patch.object(
        subprocess, "Popen", side_effect=OSError("no exec")
    ) as popen:
        assert setup_obj.start_services() is False
    assert popen.call_count == 1
    out = capsys.readouterr().out
    assert "❌ Error starting proxy: no exec" in out


# -------------------------------------------------------- check_services


def test_check_services_reports_both_down_when_curl_raises(setup_obj, capsys):
    with mock.patch.object(subprocess, "run", side_effect=OSError("boom")) as run:
        assert setup_obj.check_services() == (False, False)
    assert run.call_count == 2
    out = capsys.readouterr().out
    assert "  Ollama:  ⚠️  Not running" in out
    assert "  Proxy:   ⚠️  Not running" in out


def test_check_services_returns_flags_from_returncodes(setup_obj, capsys):
    results = [completed(returncode=0), completed(returncode=7)]
    with mock.patch.object(subprocess, "run", side_effect=results) as run:
        assert setup_obj.check_services() == (True, False)
    assert run.call_count == 2
    assert run.call_args_list[0].args[0] == [
        "curl",
        "-s",
        "http://127.0.0.1:11434/api/tags",
    ]
    assert run.call_args_list[1].args[0] == [
        "curl",
        "-s",
        "http://127.0.0.1:8000/health",
    ]
    out = capsys.readouterr().out
    assert "  Ollama:  ✅ Running" in out
    assert "  Proxy:   ⚠️  Not running" in out


# ------------------------------------------------------ configure_models


def test_configure_models_uses_the_namespaced_default_when_input_empty(setup_obj, capsys):
    with mock.patch.object(subprocess, "run", side_effect=OSError("down")), \
            mock.patch("builtins.input", return_value="  "):
        setup_obj.configure_models()

    assert setup_obj.config == {
        "agent_planner_model": "meta/llama-3.3-70b-instruct",
        "agent_executor_model": "meta/llama-3.3-70b-instruct",
        "agent_verifier_model": "meta/llama-3.3-70b-instruct",
    }
    out = capsys.readouterr().out
    assert "   Planner:  meta/llama-3.3-70b-instruct" in out
    assert "⚠️  Ollama not responding:" in out


def test_configure_models_uses_operator_input_verbatim(setup_obj):
    with mock.patch.object(subprocess, "run", side_effect=OSError("down")), \
            mock.patch("builtins.input", return_value="my-model"):
        setup_obj.configure_models()
    assert set(setup_obj.config.values()) == {"my-model"}


# --------------------------------------------------------- update_env


def test_update_env_returns_false_when_env_missing(setup_obj, capsys):
    assert setup_obj.update_env() is False
    out = capsys.readouterr().out
    assert "⚠️  .env file not found!" in out
    assert not (setup_obj.repo_path / ".env").exists()


# ---------------------------------------------------------- run() paths


def test_run_short_circuits_when_proxy_already_running(setup_obj, capsys, monkeypatch):
    """The exact strings printed on the 'already running' path."""
    with mock.patch.object(subprocess, "run", side_effect=[completed(7), completed(0)]):
        find = mock.Mock()
        configure = mock.Mock()
        monkeypatch.setattr(setup_obj, "find_local_models", find)
        monkeypatch.setattr(setup_obj, "configure_models", configure)

        setup_obj.run()

    find.assert_not_called()
    configure.assert_not_called()
    out = capsys.readouterr().out
    assert "\n✅ Proxy is already running!" in out
    assert "   Skipping startup. You're ready to go." in out
    assert "✅ Setup Complete!" in out
    assert "🚀 Starting proxy server..." not in out


def test_run_exits_on_keyboard_interrupt(setup_obj, capsys):
    with mock.patch.object(subprocess, "run", side_effect=OSError("down")):
        with mock.patch.object(setup_obj, "find_local_models", side_effect=KeyboardInterrupt):
            with pytest.raises(SystemExit) as excinfo:
                setup_obj.run()
    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "❌ Setup cancelled." in out


def test_the_script_starts_the_wizard(monkeypatch, tmp_path, capsys):
    """The last line was once cut off (``setup.r``), so the script ended in an AttributeError."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("builtins.input", mock.Mock(side_effect=AssertionError("must not ask")))
    with mock.patch.object(subprocess, "run", return_value=completed(0)):
        runpy.run_path(setup_local_models.__file__, run_name="__main__")
    out = capsys.readouterr().out
    assert "Setup Wizard" in out and "✅ Setup Complete!" in out


def test_start_services_is_not_ready_while_nothing_answers(setup_obj, monkeypatch, capsys):
    """curl returns 7 when it cannot connect; that was reported as ready."""
    make_venv_python(setup_obj.repo_path)
    waits = []
    _record_sleeps(monkeypatch, waits)
    probes = [completed(7), completed(7), completed(0)]
    with mock.patch.object(subprocess, "Popen"), \
            mock.patch.object(subprocess, "run", side_effect=probes) as run:
        assert setup_obj.start_services() is True
    assert run.call_count == 3 and waits == [0.5, 0.5]
    assert run.call_args.args[0][-1] == "http://127.0.0.1:8000/health"

    with mock.patch.object(subprocess, "Popen"), \
            mock.patch.object(subprocess, "run", return_value=completed(7)):
        assert setup_obj.start_services() is False
    assert "took too long" in capsys.readouterr().out


def test_update_env_changes_only_the_three_model_lines(setup_obj):
    env = setup_obj.repo_path / ".env"
    env.write_text("PORT=1\nAGENT_PLANNER_MODEL=a\nAGENT_EXECUTOR_MODEL=b\nAGENT_VERIFIER_MODEL=c\nLAST=2\n")
    setup_obj.config = {"agent_planner_model": "p", "agent_executor_model": "e", "agent_verifier_model": "v"}
    assert setup_obj.update_env() is True
    assert env.read_text() == (
        "PORT=1\nAGENT_PLANNER_MODEL=p\nAGENT_EXECUTOR_MODEL=e\nAGENT_VERIFIER_MODEL=v\nLAST=2\n")
