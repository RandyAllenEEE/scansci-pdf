"""Dependency checking and graceful degradation."""

from __future__ import annotations

import importlib
from importlib.util import find_spec
from typing import Any

from .log import get_logger

log = get_logger()

# Core dependencies (required)
CORE_DEPS = {
    "requests": "HTTP client",
    "bs4": "HTML parsing (beautifulsoup4)",
    "mcp": "MCP protocol",
    "typer": "CLI framework",
    "uvicorn": "ASGI server (MCP HTTP transport)",
    "pymupdf": "PDF text extraction (PyMuPDF)",
}

# Optional dependencies
OPTIONAL_DEPS = {
    "socks": "SOCKS proxy support (requests[socks])",
    "Crypto": "WebVPN AES encryption (pycryptodome)",
    "patchright": "Stealth browser backend (default; open-source Playwright fork)",
    "camoufox": "Anti-detect Firefox fallback browser backend",
}

_STARTUP_DEFERRED_DEPS = frozenset({"camoufox", "pymupdf"})
_feature_status: dict[str, bool] = {}


def check_dependency(module_name: str) -> bool:
    """Check if a Python module is available."""
    try:
        importlib.import_module(module_name)
        return True
    except ImportError:
        return False


def check_all(*, startup: bool = False) -> dict[str, dict[str, Any]]:
    """Check dependencies, deferring heavy imports at server startup."""
    result = {"core": {}, "optional": {}}

    for group, dependencies in (("core", CORE_DEPS), ("optional", OPTIONAL_DEPS)):
        for module, desc in dependencies.items():
            if startup and module in _STARTUP_DEFERRED_DEPS:
                available = find_spec(module) is not None
            else:
                available = check_dependency(module)
            result[group][module] = {
                "available": available,
                "description": desc,
                "required": group == "core",
            }

    return result


def is_feature_available(feature: str) -> bool:
    """Check if a feature's dependencies are met."""
    if feature in _feature_status:
        return _feature_status[feature]

    feature_deps = {
        "socks_proxy": ["socks"],
        "instsci": ["Crypto", "patchright"],
        "html_parse": ["bs4"],
    }

    deps = feature_deps.get(feature, [])
    available = all(check_dependency(d) for d in deps)
    _feature_status[feature] = available
    return available


def warn_missing(feature: str, module: str) -> None:
    """Log a warning when an optional dependency is missing."""
    log.warning(f"Feature '{feature}' disabled: install '{module}' to enable")


def print_status(*, startup: bool = False) -> None:
    """Print dependency status to stderr."""
    report = check_all(startup=startup)
    deferred = _STARTUP_DEFERRED_DEPS if startup else ()

    log.info("=== Dependency Status ===")

    all_ok = True
    for module, info in report["core"].items():
        if info["available"]:
            status = "found; import deferred" if module in deferred else "OK"
        else:
            status = "MISSING"
            all_ok = False
        log.info(f"  [{status}] {module} - {info['description']}")

    if not all_ok:
        log.warning("Some core dependencies are missing! Install with: pip install scansci-pdf")

    has_optional = False
    for module, info in report["optional"].items():
        if info["available"]:
            status = "found; import deferred" if module in deferred else "OK"
        else:
            status = "optional"
            has_optional = True
        log.info(f"  [{status}] {module} - {info['description']}")

    if has_optional:
        log.info("  Install optional deps: pip install scansci-pdf[fast,vpnsci]")

    # Service credentials are optional but high-leverage; surface them during
    # every `scansci-pdf check` so users know they can enable fast/semantic lanes.
    try:
        from .config import load_config
        config = load_config()
        log.info("=== Service Configuration ===")
        elsevier_state = "OK" if config.get("elsevier_api_key") else "optional"
        log.info(
            f"  [{elsevier_state}] elsevier_api_key - ScienceDirect fast-track"
            + ("" if config.get("elsevier_api_key") else " (run: scansci-pdf elsevier-setup)")
        )
        sciverse_state = "OK" if config.get("sciverse_api_key") else "optional"
        log.info(
            f"  [{sciverse_state}] sciverse_api_key - semantic evidence/metadata/relations"
            + ("" if config.get("sciverse_api_key") else " (run: scansci-pdf sciverse-setup --token <token> --test)")
        )
    except Exception:
        pass

    log.info("========================")
