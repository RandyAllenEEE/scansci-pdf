"""Per-request browser settings, independent of saved user configuration."""

from __future__ import annotations

from typing import Any

MODES = ("auto", "headless", "headed")


def request_config(config: dict[str, Any], browser_mode: str | None = None) -> dict[str, Any]:
    result = dict(config)
    mode = browser_mode if browser_mode is not None else result.get("browser_mode", "")
    if mode:
        if mode not in MODES:
            raise ValueError(f"browser_mode must be one of {', '.join(MODES)}")
        result["browser_mode"] = mode
        result["browser_headless"] = mode != "headed"
        result["scihub_browser_headless"] = mode != "headed"
        if mode in ("auto", "headless"):
            # Interactive authentication is dispatched through the login MCP tool.
            result["auto_relogin"] = False
            result["cn_auto_login"] = False
            result["scihub_turnstile_click"] = False
    return result


def browser_identity(config: dict[str, Any] | None) -> tuple:
    config = config or {}
    return tuple(str(config.get(key, "")) for key in (
        "browser_mode", "browser_backend", "browser_headless",
        "scihub_browser_headless", "browser_executable", "browser_static_proxy",
        "network_proxy", "ego_lite_cdp_url", "chrome_profile_dir",
    ))
