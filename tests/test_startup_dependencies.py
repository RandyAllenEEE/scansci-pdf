"""The MCP CLI defers Camoufox imports while the diagnostic checks them."""

from importlib.machinery import ModuleSpec
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
import uvicorn
from typer.testing import CliRunner

from scansci_pdf import config, deps, main, server


@pytest.mark.parametrize(
    ("command", "installed", "importable", "status", "check"),
    [
        (("run",), True, True, "found; import deferred", "probe"),
        (("run",), False, False, "optional", "probe"),
        (("run", "--mode", "streamable_http"), True, False, "found; import deferred", "probe"),
        (("check",), True, True, "OK", "import"),
        (("check",), True, False, "optional", "import"),
    ],
)
def test_camoufox_dependency_check(monkeypatch, command, installed, importable, status, check):
    import_module = deps.importlib.import_module
    camoufox_import = Mock(
        return_value=ModuleType("camoufox"),
        side_effect=None if importable else ImportError("unavailable Camoufox"),
    )

    def check_import(name, package=None):
        if name == "camoufox":
            return camoufox_import()
        return import_module(name, package)

    probe = Mock(return_value=ModuleSpec("camoufox", loader=None) if installed else None)
    info = Mock()
    stdio_run = Mock()
    http_run = Mock()
    asgi_app = object()
    monkeypatch.setenv("SCANSCI_PDF_PROFILE", "default")
    monkeypatch.setattr(deps.importlib, "import_module", check_import)
    monkeypatch.setattr(deps, "find_spec", probe)
    monkeypatch.setattr(deps.log, "info", info)
    monkeypatch.setattr(config, "load_config", lambda: {})
    monkeypatch.setattr(
        server, "mcp_app", SimpleNamespace(run=stdio_run, streamable_http_app=lambda: asgi_app)
    )
    monkeypatch.setattr(uvicorn, "run", http_run)

    result = CliRunner().invoke(main.app, command)

    assert result.exit_code == 0, result.exception
    if check == "probe":
        probe.assert_called_once_with("camoufox")
        camoufox_import.assert_not_called()
    else:
        camoufox_import.assert_called_once_with()
        probe.assert_not_called()
    assert any(f"[{status}] camoufox - " in call.args[0] for call in info.call_args_list)
    if command == ("run",):
        stdio_run.assert_called_once_with(transport="stdio")
    elif "streamable_http" in command:
        http_run.assert_called_once_with(asgi_app, host="127.0.0.1", port=8000)
