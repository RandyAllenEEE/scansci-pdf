"""Versioned runtime setup must preserve data and earlier working versions."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts" / "run_scansci.py"
    spec = importlib.util.spec_from_file_location("scansci_launcher_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = tmp_path / "plugin"
    (source / "src").mkdir(parents=True)
    (source / "config").mkdir()
    (source / "src" / "example.py").write_text("version = 1")
    (source / "pyproject.toml").write_text('[project]\nversion = "1.22.0"\n')
    (source / "config" / "runtime-requirements.txt").write_text("")
    monkeypatch.setattr(module, "ROOT", source)
    monkeypatch.setattr(module, "runtime_root", lambda: tmp_path / "runtime")
    monkeypatch.setattr(module.shutil, "which", lambda name: "uv")
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[1] == "venv":
            executable = Path(command[-1]) / ("Scripts/python.exe" if module.os.name == "nt" else "bin/python")
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.write_bytes(b"test interpreter")

    monkeypatch.setattr(module.subprocess, "run", run)
    return module, commands


def test_runtime_is_cached_and_follows_source(launcher):
    module, commands = launcher
    first = module.prepare_runtime()
    old_ready = (first.parent.parent / "ready.json").read_bytes()
    initial_calls = len(commands)
    assert module.prepare_runtime() == first and len(commands) == initial_calls
    (module.ROOT / "src" / "example.py").write_text("version = 2")
    second = module.prepare_runtime()
    assert first != second and first.is_file() and second.is_file()
    assert (first.parent.parent / "ready.json").read_bytes() == old_ready


def test_failed_upgrade_preserves_config_and_ready_runtime(launcher, monkeypatch):
    module, _ = launcher
    first = module.prepare_runtime()
    data = module.runtime_root() / "data"
    data.mkdir()
    config = data / "config.json"
    config.write_text('{"browser_mode":"auto","custom":"persisted"}')
    session = data / "session.json"
    session.write_text('{"session":"test-only"}')
    (module.ROOT / "pyproject.toml").write_text('[project]\nversion = "1.23.0"\n')
    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(1, command)
    monkeypatch.setattr(module.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        module.prepare_runtime()
    assert first.is_file() and (first.parent.parent / "ready.json").is_file()
    assert json.loads(config.read_text())["custom"] == "persisted"
    assert json.loads(session.read_text())["session"] == "test-only"
    assert len(list((module.runtime_root() / "runtimes").glob("*/ready.json"))) == 1


def test_runtime_retries_ensurepip_after_interrupted_bootstrap(launcher, monkeypatch):
    module, commands = launcher
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    created = []
    ensurepip_calls = 0
    pip_available = False

    def create_venv(location):
        created.append(location)
        executable = location / ("Scripts/python.exe" if module.os.name == "nt" else "bin/python")
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.touch()

    def run(command, **kwargs):
        nonlocal ensurepip_calls, pip_available
        commands.append(command)
        if command[1:] == ["-m", "pip", "--version"]:
            return subprocess.CompletedProcess(command, 0 if pip_available else 1)
        if command[1:] == ["-m", "ensurepip", "--upgrade"]:
            ensurepip_calls += 1
            if ensurepip_calls == 1:
                raise subprocess.CalledProcessError(1, command)
            pip_available = True
        if command[1:4] == ["-m", "pip", "install"]:
            assert pip_available, "pip must be repaired before installing dependencies"
        return subprocess.CompletedProcess(command, 0)

    class FakeEnvBuilder:
        def __init__(self, *, with_pip):
            assert with_pip is False

        def create(self, location):
            create_venv(location)

    monkeypatch.setattr(module.venv, "EnvBuilder", FakeEnvBuilder)
    monkeypatch.setattr(module.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError):
        module.prepare_runtime()
    assert not (created[0] / "ready.json").exists()

    executable = module.prepare_runtime()
    assert executable.parent.parent == created[0]
    assert (created[0] / "ready.json").is_file()
    assert len(created) == 1
    assert ensurepip_calls == 2

    completed_commands = len(commands)
    assert module.prepare_runtime() == executable
    assert len(commands) == completed_commands


def test_launch_reads_stable_data_directory(launcher, monkeypatch):
    module, _ = launcher
    executable = module.prepare_runtime()
    monkeypatch.setattr(module.sys, "argv", ["run_scansci.py", "run"])
    monkeypatch.delenv("SCANSCI_PDF_DATA_DIR", raising=False)
    calls = []
    monkeypatch.setattr(module.subprocess, "call", lambda command, **kwargs: calls.append((command, kwargs)) or 0)
    assert module.main() == 0
    command, kwargs = calls[0]
    assert command[:3] == [str(executable), "-m", "scansci_pdf"]
    assert Path(kwargs["env"]["SCANSCI_PDF_DATA_DIR"]) == module.runtime_root() / "data"
    if module.os.name == "nt":
        assert kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW


def test_explicit_data_directory_survives_upgrade(launcher, tmp_path, monkeypatch):
    module, _ = launcher
    saved = tmp_path / "existing data"
    monkeypatch.setenv("SCANSCI_PDF_DATA_DIR", str(saved))
    monkeypatch.setattr(module.sys, "argv", ["run_scansci.py", "run"])
    observed = {}
    monkeypatch.setattr(module.subprocess, "call", lambda command, **kwargs: observed.update(kwargs["env"]) or 0)
    module.main()
    assert observed["SCANSCI_PDF_DATA_DIR"] == str(saved)


def test_bootstrap_imports_without_installed_dependencies():
    script = Path(__file__).resolve().parents[1] / "scripts/run_scansci.py"
    code = "import runpy,sys; runpy.run_path(sys.argv[1],run_name='bootstrap_check'); print('stdlib bootstrap ready')"
    result = subprocess.run(
        [sys.executable, "-S", "-B", "-c", code, str(script)],
        capture_output=True, text=True, check=True, timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    assert "stdlib bootstrap ready" in result.stdout
