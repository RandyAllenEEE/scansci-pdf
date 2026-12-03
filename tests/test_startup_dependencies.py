"""The MCP CLI defers heavy imports while the diagnostic checks them."""

from importlib.machinery import ModuleSpec
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
import uvicorn
from typer.testing import CliRunner

from scansci_pdf import config, deps, main, server


@pytest.mark.parametrize(
    ("module", "missing_status"), [("camoufox", "optional"), ("pymupdf", "MISSING")]
)
@pytest.mark.parametrize(
    ("command", "installed", "importable", "status", "check"),
    [
        (("run",), True, True, "found; import deferred", "probe"),
        (("run",), False, False, "missing", "probe"),
        (("run", "--mode", "streamable_http"), True, False, "found; import deferred", "probe"),
        (("check",), True, True, "OK", "import"),
        (("check",), True, False, "missing", "import"),
    ],
)
def test_deferred_dependency_check(
    monkeypatch, module, missing_status, command, installed, importable, status, check
):
    import_module = deps.importlib.import_module
    find_spec = deps.find_spec
    deferred_import = Mock(
        return_value=ModuleType(module),
        side_effect=None if importable else ImportError(f"unavailable {module}"),
    )

    def check_import(name, package=None):
        if name == module:
            return deferred_import()
        return import_module(name, package)

    probe = Mock(return_value=ModuleSpec(module, loader=None) if installed else None)

    def check_spec(name):
        return probe(name) if name == module else find_spec(name)

    info = Mock()
    stdio_run = Mock()
    http_run = Mock()
    asgi_app = object()
    monkeypatch.setenv("SCANSCI_PDF_PROFILE", "default")
    monkeypatch.setattr(deps.importlib, "import_module", check_import)
    monkeypatch.setattr(deps, "find_spec", check_spec)
    monkeypatch.setattr(deps.log, "info", info)
    monkeypatch.setattr(config, "load_config", lambda: {})
    monkeypatch.setattr(
        server, "mcp_app", SimpleNamespace(run=stdio_run, streamable_http_app=lambda: asgi_app)
    )
    monkeypatch.setattr(uvicorn, "run", http_run)

    result = CliRunner().invoke(main.app, command)

    assert result.exit_code == 0, result.exception
    if check == "probe":
        probe.assert_called_once_with(module)
        deferred_import.assert_not_called()
    else:
        deferred_import.assert_called_once_with()
        probe.assert_not_called()
    if status == "missing":
        status = missing_status
    assert any(f"[{status}] {module} - " in call.args[0] for call in info.call_args_list)
    if command == ("run",):
        stdio_run.assert_called_once_with(transport="stdio")
    elif "streamable_http" in command:
        http_run.assert_called_once_with(asgi_app, host="127.0.0.1", port=8000)


def test_pdf_extractor_loads_pymupdf_on_first_extraction(tmp_path):
    import pymupdf

    pdf_path = tmp_path / "paper.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((30, 40), "Sample paper")
        pdf.save(pdf_path)

    code = """
from pathlib import Path
import sys
from scansci_pdf.extractors import pdf_extractor

assert 'pymupdf' not in sys.modules
path = Path(sys.argv[1])
assert pdf_extractor.extract_text(path) == 'Sample paper'
assert 'pymupdf' in sys.modules
assert pdf_extractor.extract_from_bytes(path.read_bytes()) == 'Sample paper'
"""
    source = Path(__file__).resolve().parents[1] / "src"
    subprocess.run(
        [sys.executable, "-B", "-c", code, str(pdf_path)],
        env={**os.environ, "PYTHONPATH": str(source)},
        check=True,
        timeout=15,
    )
