"""Real local-browser acceptance. Run with SCANSCI_BROWSER_TEST=1."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import threading
import time

import fitz
import pytest

from scansci_pdf import browser_engine as engine
from scansci_pdf.browser_policy import request_config

pytestmark = pytest.mark.skipif(
    os.environ.get("SCANSCI_BROWSER_TEST") != "1",
    reason="explicit local-browser acceptance run",
)


@pytest.fixture(scope="module")
def website():
    with fitz.open() as doc:
        for index in range(3):
            page = doc.new_page()
            page.insert_text((40, 50), f"Browser download acceptance paper. Page {index + 1}")
            page.insert_text((40, 80), "Equation (1): P = V I cos(phi)")
            for y in range(110, 750, 14):
                page.insert_text((40, y), "Sample full text with formulae, figure captions, and table values.")
            page.draw_polyline([(40 + i * 4, 200 + (i % 9) * 3) for i in range(80)])
        pdf = doc.tobytes()
    assert len(pdf) > 5000
    counter = {"throttle": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/attachment.pdf")
                self.end_headers()
                return
            status = 200
            headers = {}
            content = b""
            content_type = "text/html"
            if self.path == "/dynamic":
                content = b'<button id="download" onclick="setTimeout(()=>{location.href=\'/attachment.pdf\'},120)">Download PDF</button>'
            elif self.path == "/protected.pdf" and "session=verified" not in self.headers.get("Cookie", ""):
                status = 401
                content = b"<html>Sign in through your institution</html>"
            elif self.path == "/login":
                content = b"<html>Session established</html>"
                headers["Set-Cookie"] = "session=verified; Path=/; Max-Age=1200"
            elif self.path == "/throttle.pdf" and counter["throttle"] == 0:
                counter["throttle"] += 1
                status = 429
                content = b"<html>Rate limited</html>"
            elif self.path == "/slow":
                time.sleep(1)
                content = b"<html>slow response</html>"
            elif self.path == "/corrupt.pdf":
                content_type = "application/pdf"
                content = b"%PDF-1.4\n" + b"invalid" * 1000 + b"%%EOF"
            elif self.path.endswith(".pdf"):
                content_type = "application/pdf"
                content = pdf
                if self.path == "/attachment.pdf":
                    headers["Content-Disposition"] = 'attachment; filename="paper.pdf"'
            else:
                content = b"<html>Example article page</html>"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(content)
            except (ConnectionError, OSError):
                pass

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=http.serve_forever, daemon=True)
    worker.start()
    yield f"http://127.0.0.1:{http.server_address[1]}", pdf
    engine.close_shared_browser()
    http.shutdown()
    http.server_close()
    worker.join(timeout=5)


@pytest.mark.parametrize("mode,route", [
    (mode, route) for mode in ("auto", "headless", "headed")
    for route in ("/direct.pdf", "/attachment.pdf", "/redirect", "/dynamic")
])
def test_download_bytes_and_render_match(website, tmp_path, mode, route):
    base, pdf = website
    cfg = request_config({"browser_backend": "patchright"}, mode)
    output = tmp_path / "论文 with spaces.pdf"
    assert engine.download_pdf_via_browser(base + route, output, cfg, timeout=5)
    assert hashlib.sha256(output.read_bytes()).digest() == hashlib.sha256(pdf).digest()
    with fitz.open(stream=pdf, filetype="pdf") as expected, fitz.open(output) as actual:
        assert actual.page_count == expected.page_count == 3
        for left, right in zip(expected, actual):
            assert left.get_text() == right.get_text()
            assert left.get_pixmap().samples == right.get_pixmap().samples


def test_login_cookie_persists_across_modes(website, tmp_path):
    base, _ = website
    engine.close_shared_browser()
    profile = tmp_path / "profile"
    ctx = engine.get_persistent_context(profile, request_config({"browser_backend": "patchright"}, "headed"))
    try:
        page = ctx.new_page()
        assert page.goto(base + "/protected.pdf").status == 401
        page.goto(base + "/login")
    finally:
        ctx.close()
    ctx = engine.get_persistent_context(profile, request_config({"browser_backend": "patchright"}, "headless"))
    try:
        assert any(cookie["name"] == "session" for cookie in ctx.cookies())
        assert ctx.request.get(base + "/protected.pdf").status == 200
        ctx.clear_cookies()
        assert ctx.request.get(base + "/protected.pdf").status == 401
    finally:
        ctx.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows desktop window inspection")
def test_auto_download_has_no_visible_browser_window(website, tmp_path):
    import ctypes
    import psutil
    from ctypes import wintypes

    engine.close_shared_browser()
    visible = set()
    stopped = threading.Event()
    parent = psutil.Process()
    user32 = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def observe():
        while not stopped.wait(0.02):
            try:
                owned = {process.pid for process in parent.children(recursive=True)}
            except psutil.Error:
                continue
            def visit(hwnd, _):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value in owned and user32.IsWindowVisible(hwnd):
                    visible.add(pid.value)
                return True
            user32.EnumWindows(callback_type(visit), 0)
    watcher = threading.Thread(target=observe, daemon=True)
    watcher.start()
    try:
        cfg = request_config({"browser_backend": "patchright", "browser_mode": "auto"})
        assert engine.download_pdf_via_browser(website[0] + "/dynamic", tmp_path / "auto.pdf", cfg, timeout=5)
    finally:
        engine.close_shared_browser()
        stopped.set()
        watcher.join(timeout=5)
    assert not visible, f"Auto download opened visible windows for owned processes {visible}"


def test_browser_crash_recovers_and_mode_changes(website, tmp_path):
    base, _ = website
    cfg = request_config({"browser_backend": "patchright"}, "headless")
    browser, _ = engine._get_shared_browser(cfg)
    browser.close()
    assert engine.download_pdf_via_browser(base + "/attachment.pdf", tmp_path / "recovered.pdf", cfg, timeout=5)
    before, _ = engine._get_shared_browser(cfg)
    after, _ = engine._get_shared_browser(request_config({"browser_backend": "patchright"}, "headed"))
    assert before is not after and after.is_connected()
    engine.close_shared_browser()


def test_failed_download_preserves_existing_file(website, tmp_path):
    base, _ = website
    cfg = request_config({"browser_backend": "patchright"}, "headless")
    output = tmp_path / "existing.pdf"
    output.write_bytes(b"existing user file")
    assert not engine.download_pdf_via_browser(base + "/corrupt.pdf", output, cfg, timeout=2)
    assert output.read_bytes() == b"existing user file"
    assert not engine.download_pdf_via_browser(base + "/slow", tmp_path / "timeout.pdf", cfg, timeout=0.1)
    assert not (tmp_path / "timeout.pdf").exists()
    assert not list(tmp_path.glob("*.part"))


def test_user_closes_download_page(website, tmp_path, monkeypatch):
    cfg = request_config({"browser_backend": "patchright"}, "headless")
    _, context = engine._get_shared_browser(cfg)
    page = context.new_page()
    page.close()
    monkeypatch.setattr(context, "new_page", lambda: page)
    output = tmp_path / "canceled.pdf"
    assert not engine.download_pdf_via_browser(website[0] + "/dynamic", output, cfg, timeout=1)
    assert not output.exists()


def test_rate_limit_can_retry(website, tmp_path):
    base, _ = website
    cfg = request_config({"browser_backend": "patchright"}, "headless")
    assert not engine.download_pdf_via_browser(base + "/throttle.pdf", tmp_path / "rate.pdf", cfg, timeout=1)
    assert engine.download_pdf_via_browser(base + "/throttle.pdf", tmp_path / "rate.pdf", cfg, timeout=5)
