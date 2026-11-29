"""Regressions for persistent settings and task-specific download outputs."""

import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import fitz
import pytest

from scansci_pdf import config, server, sources
from scansci_pdf.browser_policy import request_config


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "data" / "config.json")
    monkeypatch.setattr(sources, "DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("SCANSCI_PDF_DATA_DIR", str(tmp_path / "data"))
    return tmp_path


@pytest.fixture
def paper(tmp_path):
    path = tmp_path / "original" / "论文 with spaces.pdf"
    path.parent.mkdir()
    with fitz.open() as document:
        for index in range(3):
            page = document.new_page()
            page.insert_text((72, 72), f"Sample research paper page {index + 1}. " * 30)
        document.save(path)
    return path


def record(paper, identifier="10.1000/one"):
    return {"success": True, "file": str(paper), "doi": identifier, "identifier": identifier,
            "source": "Crossref", "strategy": "fastest"}


def test_config_origin_and_restart(isolated):
    initial = json.loads(server.scansci_pdf_config(key="browser_backend"))
    assert initial["origin"] == "default"
    assert initial["configured"] is False
    config.update_config("scihub_enabled", "false")
    disabled = json.loads(server.scansci_pdf_config(key="scihub_enabled"))
    assert disabled["origin"] == "saved" and disabled["configured"] and disabled["value"] is False
    config.update_config("email", "researcher@institution.edu")
    config.update_config("browser_mode", "headless")
    changed = json.loads(server.scansci_pdf_config(key="browser_mode"))
    assert changed["origin"] == "saved" and changed["configured"]
    cookie = config.DATA_DIR / "cache" / "session.json"
    cookie.parent.mkdir()
    cookie.write_text('{"session":"test-only"}', encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    code = (
        "from scansci_pdf.config import load_config, DEFAULT_CONFIG; "
        "DEFAULT_CONFIG['added_in_next_version']=42; "
        "c=load_config(); assert c['browser_mode']=='headless'; "
        "assert c['email']=='researcher@institution.edu'; assert c['added_in_next_version']==42"
    )
    subprocess.run([sys.executable, "-B", "-c", code], env=env, check=True, capture_output=True)
    assert json.loads(cookie.read_text()) == {"session": "test-only"}


def test_config_updates_from_multiple_processes(isolated):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    processes = [
        subprocess.Popen(
            [sys.executable, "-B", "-c",
             f"from scansci_pdf.config import update_config; update_config('custom_{index}', 'value_{index}')"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ) for index in range(5)
    ]
    for process in processes:
        _, error = process.communicate(timeout=20)
        assert process.returncode == 0, error
    saved = config.read_saved_config()
    assert all(saved[f"custom_{index}"] == f"value_{index}" for index in range(5))


def test_interrupted_write_preserves_config(isolated, monkeypatch):
    config.update_config("email", "first@institution.edu")
    previous = config.CONFIG_FILE.read_bytes()
    def fail_replace(*args):
        raise OSError("simulated interrupted write")
    monkeypatch.setattr("scansci_pdf.storage.os.replace", fail_replace)
    with pytest.raises(OSError):
        config.update_config("email", "second@institution.edu")
    assert config.CONFIG_FILE.read_bytes() == previous
    assert not list(config.DATA_DIR.glob("*.tmp"))


def test_corrupted_config_preserved(isolated):
    config.DATA_DIR.mkdir()
    config.CONFIG_FILE.write_bytes(b'{"broken":')
    with pytest.raises(ValueError, match="Cannot read configuration"):
        config.update_config("email", "researcher@institution.edu")
    assert config.CONFIG_FILE.read_bytes() == b'{"broken":'


@pytest.mark.parametrize("mode,headless", [("auto", True), ("headless", True), ("headed", False)])
def test_request_settings_do_not_leak(mode, headless):
    saved = {"browser_headless": False, "auto_relogin": True}
    request = request_config(saved, mode)
    assert request["browser_headless"] is headless
    assert saved == {"browser_headless": False, "auto_relogin": True}
    assert request_config(saved, "headed")["auto_relogin"] is True


def test_invalid_browser_mode():
    with pytest.raises(ValueError, match="browser_mode"):
        request_config({}, "invalid")


@pytest.mark.parametrize("legacy,expected", [(False, "auto"), (True, "headless")])
def test_legacy_config_keeps_background_default(isolated, legacy, expected):
    config.DATA_DIR.mkdir()
    original = json.dumps({"browser_headless": legacy, "email": "researcher@institution.edu"})
    config.CONFIG_FILE.write_text(original, encoding="utf-8")
    effective = config.load_config()
    assert effective["browser_mode"] == expected
    assert request_config(effective)["browser_headless"] is True
    assert config.CONFIG_FILE.read_text(encoding="utf-8") == original


def test_cache_is_copied_to_requested_directory(paper, tmp_path):
    original = paper.read_bytes()
    result = sources._materialize_cached_result(record(paper), tmp_path / "项目 B", {})
    assert Path(result["file"]).parent == tmp_path / "项目 B"
    assert Path(result["file"]).read_bytes() == original == paper.read_bytes()
    second = sources._materialize_cached_result(record(paper), tmp_path / "项目 B", {})
    assert result["file"] == second["file"]


def test_cache_missing_corrupt_and_restricted(paper, tmp_path):
    row = record(paper)
    assert sources._materialize_cached_result(row, tmp_path / "out", {"download_strategy": "legal_only"}) is None
    grey = {**row, "source": "Sci-Hub"}
    assert sources._materialize_cached_result(grey, tmp_path / "out", {"scihub_enabled": False}) is None
    paper.write_bytes(b"%PDF-incomplete")
    assert sources._materialize_cached_result(row, tmp_path / "out", {}) is None
    paper.unlink()
    assert sources._materialize_cached_result(row, tmp_path / "out", {}) is None


def test_cache_filename_collision_preserves_both(paper, tmp_path):
    target = tmp_path / "output"
    target.mkdir()
    collision = target / paper.name
    collision.write_bytes(b"existing user file")
    result = sources._materialize_cached_result(record(paper), target, {})
    assert Path(result["file"]).name != collision.name
    assert collision.read_bytes() == b"existing user file"
    assert Path(result["file"]).read_bytes() == paper.read_bytes()


def test_concurrent_same_paper_different_outputs(isolated, monkeypatch):
    barrier = threading.Barrier(2)
    seen = []
    def download(identifier, output_dir, **kwargs):
        barrier.wait(timeout=5)
        seen.append(kwargs["config"]["browser_mode"])
        return {"success": True, "file": str(output_dir)}
    monkeypatch.setattr(sources, "_download_impl", download)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        futures = [
            pool.submit(sources.download, "10.1000/one", isolated / mode, browser_mode=mode)
            for mode in ("headless", "headed")
        ]
        assert all(future.result(timeout=10)["success"] for future in futures)
    assert set(seen) == {"headless", "headed"}
    assert not sources._INFLIGHT


def test_batch_resume_copies_files_and_retries_missing(isolated, paper, monkeypatch):
    cfg = {**config.load_config(), "output_dir": str(isolated / "fallback"),
           "download_strategy": "fastest", "scihub_enabled": False}
    monkeypatch.setattr(server, "load_config", lambda: cfg)
    calls = []
    def lanes(entries, output_dir, *, config, **kwargs):
        calls.append([entry.identifier for entry in entries])
        assert config["browser_headless"] is True
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        rows = []
        for entry in entries:
            destination = Path(output_dir) / (entry.identifier.replace("/", "_") + ".pdf")
            destination.write_bytes(paper.read_bytes())
            rows.append(record(destination, entry.identifier))
        return rows
    monkeypatch.setattr("scansci_pdf.pipeline.run_lanes", lanes)
    ids = ["10.1000/one", "10.1000/two", "10.1000/three"]
    def run(directory):
        return json.loads(server.scansci_pdf_batch_download(
            identifiers=ids, output_dir=str(directory), browser_mode="headless", lanes=True, batch_id="test-resume",
        ))
    first = run(isolated / "project A")
    assert first["succeeded"] == 3
    second = run(isolated / "项目 B")
    assert second["skipped_completed"] == 3 and len(calls) == 1
    assert all(Path(row["file"]).parent == isolated / "项目 B" for row in second["results"])
    Path(second["results"][0]["file"]).unlink()
    third = run(isolated / "项目 B")
    assert third["succeeded"] == 3 and len(calls[-1]) == 1
    assert cfg["browser_headless"] is False


@pytest.mark.parametrize("suffix", [".txt", ".bib", ".csv"])
def test_file_entry_preserves_mode_resume_and_output(isolated, monkeypatch, suffix):
    file = isolated / ("papers" + suffix)
    file.write_text(
        "@article{sample,doi={10.1000/one},title={Example}}" if suffix == ".bib"
        else ("doi\n10.1000/one\n" if suffix == ".csv" else "10.1000/one\n"),
        encoding="utf-8",
    )
    observed = {}
    def batch(identifiers, output_dir, **kwargs):
        observed.update(kwargs)
        assert identifiers == ["10.1000/one"]
        assert output_dir == str(isolated / "output")
        return json.dumps({"results": [], "succeeded": 0})
    monkeypatch.setattr(server, "_batch_download_impl", batch)
    server.scansci_pdf_batch_download(
        file=str(file), output_dir=str(isolated / "output"), browser_mode="headed",
        batch_id="test-file", resume=False, lanes=False, resolve_titles=False,
    )
    assert observed["browser_mode"] == "headed"
    assert observed["batch_id"] == "test-file" and observed["resume"] is False


def test_group_login_requests_once_per_publisher():
    failures = [
        {"doi": doi, "success": False, "action": "login_required"}
        for doi in ("10.1016/j.one", "10.1016/j.two", "10.1109/one")
    ]
    groups = server._login_requests(failures, {})
    assert sorted(len(group["identifiers"]) for group in groups) == [1, 2]
    assert all(group["login_arguments"]["kind"] == "publisher" for group in groups)


def test_headless_blocks_implicit_visible_login(monkeypatch):
    from scansci_pdf.browser_backend import launch, launch_persistent_context
    for function, args in [(launch, ()), (launch_persistent_context, ("unused",))]:
        with pytest.raises(RuntimeError, match="login_required"):
            function(*args, headless=False, config={"browser_mode": "headless"})


def test_headless_publisher_reports_login_without_waiting():
    from scansci_pdf.publisher_batch import DownloadResult, PublisherBatchDownloader
    downloader = PublisherBatchDownloader.__new__(PublisherBatchDownloader)
    downloader.config = {"browser_mode": "headless"}
    result = DownloadResult(doi="10.1000/one", status="pending")
    assert downloader._complete_login_from_current_page(None, result) is False
    assert result.state == "login_required" and "login_required" in result.reason


def test_single_download_uses_request_mode_for_attachments(isolated, paper, monkeypatch):
    cfg = config.load_config()
    monkeypatch.setattr(server, "load_config", lambda: cfg)
    seen = {}
    monkeypatch.setattr(server, "download", lambda *a, **kw: seen.update(kw["config"]) or record(paper))
    def supplementary(identifier, output_dir, configuration):
        assert configuration["browser_mode"] == "headless"
        assert configuration["browser_headless"] is True
        assert Path(output_dir) == paper.parent
        return []
    monkeypatch.setattr("scansci_pdf.supplementary.fetch_supplementary", supplementary)
    result = json.loads(server.scansci_pdf_download(
        identifier="10.1000/one", browser_mode="headless", download_si=True,
    ))
    assert result["success"] and seen["browser_mode"] == "headless"
    assert cfg["browser_headless"] is False
