"""Prepare and run the installed plugin with versioned private dependencies."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
import venv

ROOT = Path(__file__).resolve().parents[1]
storage_spec = importlib.util.spec_from_file_location("scansci_plugin_storage", ROOT / "src/scansci_pdf/storage.py")
storage = importlib.util.module_from_spec(storage_spec)
storage_spec.loader.exec_module(storage)
atomic_write_json = storage.atomic_write_json
file_lock = storage.file_lock

PROCESS_OPTIONS = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def runtime_root() -> Path:
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return codex / "plugins" / "data" / "scansci-pdf-scansci-pdf"


def source_fingerprint() -> tuple[str, str]:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    files = sorted((ROOT / "src").rglob("*.py")) + [
        ROOT / "pyproject.toml", ROOT / "config" / "runtime-requirements.txt",
    ]
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(path.read_bytes())
    return version, digest.hexdigest()


def prepare_runtime() -> Path:
    version, fingerprint = source_fingerprint()
    tag = f"{version}-py{sys.version_info.major}{sys.version_info.minor}-{fingerprint[:16]}"
    location = runtime_root() / "runtimes" / tag
    executable = location / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    ready = location / "ready.json"
    with file_lock(location.parent / f"{tag}.lock", timeout=300):
        if ready.is_file() and executable.is_file():
            record = json.loads(ready.read_text(encoding="utf-8"))
            if record.get("fingerprint") == fingerprint:
                return executable
        location.mkdir(parents=True, exist_ok=True)
        print(f"[ScanSci PDF] Preparing {version} dependencies at {location}", file=sys.stderr)
        uv = shutil.which("uv")
        if not executable.is_file():
            if uv:
                subprocess.run([uv, "venv", "--python", sys.executable, str(location)], check=True, stdout=sys.stderr, **PROCESS_OPTIONS)
            else:
                venv.EnvBuilder(with_pip=False).create(location)
        if uv:
            installer = [uv, "pip", "install", "--python", str(executable)]
        else:
            pip = [str(executable), "-m", "pip"]
            # An interrupted bootstrap can leave Python installed without pip.
            pip_status = subprocess.run(
                pip + ["--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                **PROCESS_OPTIONS,
            )
            if pip_status.returncode:
                subprocess.run(
                    [str(executable), "-m", "ensurepip", "--upgrade"],
                    check=True, stdout=sys.stderr, **PROCESS_OPTIONS,
                )
            installer = pip + ["install"]
        subprocess.run(installer + ["-r", str(ROOT / "config/runtime-requirements.txt")], check=True, stdout=sys.stderr, **PROCESS_OPTIONS)
        subprocess.run(installer + ["--no-deps", str(ROOT)], check=True, stdout=sys.stderr, **PROCESS_OPTIONS)
        subprocess.run(
            [str(executable), "-c", f"import scansci_pdf; from scansci_pdf.server import mcp_app; assert scansci_pdf.__version__ == {version!r}"],
            check=True, stdout=sys.stderr, **PROCESS_OPTIONS,
        )
        atomic_write_json(ready, {"version": version, "fingerprint": fingerprint})
    return executable


def main() -> int:
    executable = prepare_runtime()
    if sys.argv[1:] == ["--prepare"]:
        print(json.dumps({"python": str(executable), "source_root": str(ROOT)}))
        return 0
    env = dict(os.environ)
    env.setdefault("SCANSCI_PDF_DATA_DIR", str(runtime_root() / "data"))
    env.setdefault("SCANSCI_FIND_SCRIPTS_DIR", str(runtime_root() / "find-venv" / ("Scripts" if os.name == "nt" else "bin")))
    find_scripts = Path(env["SCANSCI_FIND_SCRIPTS_DIR"])
    if find_scripts.is_dir():
        env["PATH"] = str(find_scripts) + os.pathsep + env.get("PATH", "")
    args = sys.argv[1:] or ["run"]
    return subprocess.call(
        [str(executable), "-m", "scansci_pdf", *args],
        stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
        env=env, **PROCESS_OPTIONS,
    )


if __name__ == "__main__":
    raise SystemExit(main())
