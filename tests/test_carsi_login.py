"""CARSI must save verified IEEE access, including login pages and new tabs."""

from types import SimpleNamespace
from contextlib import contextmanager
import json
import os
import time

import pytest
import requests

from scansci_pdf import browser_login
from scansci_pdf.sources.carsi import CARSIClient


IEEE_BANNER = (
    "IEEE Xplore\nAccess provided by:\n"
    "Huazhong University of Science and Technology\nSign Out\nBrowse"
)


class FakePage:
    def __init__(self, url, text=""):
        self.url = url
        self.text = text

    def locator(self, selector):
        assert selector == "body"
        return SimpleNamespace(inner_text=lambda **kwargs: self.text)


def attempt_login(monkeypatch, tmp_path, pages, cookies=None, publisher="ieee", cookie_dir=None):
    cookies = cookies if cookies is not None else [
        {"name": "publisher-session", "value": "test-only", "domain": "ieeexplore.ieee.org", "path": "/"}
    ]
    context = SimpleNamespace(pages=pages, cookies=lambda: cookies)

    def open_browser(url, config, *, cookie_file, detect_login, **kwargs):
        if detect_login(context, pages[0]):
            browser_login._save_cookies_json(cookies, cookie_file)
            return True
        return False

    monkeypatch.setattr(browser_login, "open_login_browser", open_browser)
    result = browser_login.carsi_login(
        publisher,
        {"cache_dir": str(tmp_path), "carsi_idp_name": "华中科技大学", "carsi_cookie_dir": cookie_dir},
        login_url=pages[0].url,
        domains=["ieeexplore.ieee.org"] if publisher == "ieee" else ["link.springer.com"],
    )
    return result, (cookie_dir or tmp_path / "carsi_cookies") / f"{publisher}.json"


@pytest.mark.parametrize("url", [
    "https://ieeexplore.ieee.org/servlet/wayf.jsp",
    "https://ieeexplore.ieee.org/Xplore/home.jsp",
])
def test_ieee_institution_access_saves_without_generic_saml_cookie(monkeypatch, tmp_path, url):
    result, saved = attempt_login(monkeypatch, tmp_path, [FakePage(url, IEEE_BANNER)])
    assert result is True
    assert saved.is_file()


def test_carsi_detects_authenticated_popup(monkeypatch, tmp_path):
    pages = [
        FakePage("https://ieeexplore.ieee.org/servlet/wayf.jsp", "Institution Sign In"),
        FakePage("https://ieeexplore.ieee.org/Xplore/home.jsp", IEEE_BANNER),
    ]
    result, saved = attempt_login(monkeypatch, tmp_path, pages)
    assert result is True
    assert saved.is_file()


def test_carsi_custom_directory_shared_by_login_and_status(monkeypatch, tmp_path):
    from scansci_pdf import server

    cookie_dir = tmp_path / "sessions"
    cookies = [
        {"name": "session", "value": "test-only", "domain": "ieeexplore.ieee.org", "path": "/", "expires": -1}
    ]
    result, saved = attempt_login(
        monkeypatch, tmp_path, [FakePage("https://ieeexplore.ieee.org/", IEEE_BANNER)],
        cookies=cookies, cookie_dir=cookie_dir,
    )
    assert result is True
    assert json.loads(saved.read_text(encoding="utf-8")) == cookies
    old = time.time() - 25 * 3600
    os.utime(saved, (old, old))
    monkeypatch.setattr(server, "load_config", lambda: {
        "carsi_enabled": True, "carsi_cookie_dir": str(cookie_dir), "cache_dir": str(tmp_path),
    })
    raw = server.scansci_pdf_channel_status(kind="carsi")
    assert "test-only" not in raw
    status = json.loads(raw)
    assert status["access_check"] == "not_performed"
    assert status["publishers"]["ieee"] == {
        "cookie_file": str(saved), "has_cookies": True, "cookie_state": "saved",
        "cookie_age_hours": 25.0,
    }
    assert status["publishers"]["sciencedirect"]["cookie_state"] == "missing"


@pytest.fixture
def old_ieee_session(tmp_path):
    client = CARSIClient({"carsi_cookie_dir": str(tmp_path), "carsi_idp_name": "华中科技大学"})
    path = tmp_path / "ieee.json"
    now = time.time()
    cookies = [
        {"name": "past", "value": "test-only", "domain": "ieeexplore.ieee.org", "expires": now - 60},
        {"name": "current", "value": "test-only", "domain": "ieeexplore.ieee.org", "expires": now + 7200,
         "secure": True, "httpOnly": True, "sameSite": "Lax"},
        {"name": "legacy", "value": "test-only", "domain": "ieeexplore.ieee.org"},
    ]
    path.write_text(json.dumps(cookies), encoding="utf-8")
    old = now - 72 * 3600
    os.utime(path, (old, old))
    yield client, path
    client.close()


@pytest.mark.parametrize(("text", "reused"), [
    (IEEE_BANNER, True),
    ("IEEE Xplore public homepage. Institutional Sign In", False),
])
def test_ieee_old_cookie_file_uses_current_publisher_evidence(old_ieee_session, monkeypatch, text, reused):
    client, _ = old_ieee_session
    session = client._get_session("ieee")
    requests_seen = []

    def get(url, **kwargs):
        requests_seen.append(url)
        assert set(session.cookies.keys()) == {"legacy", "current"}
        assert next(c for c in session.cookies if c.name == "current").secure
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response._content = text.encode()
        response._content_consumed = True
        return response

    opened = []
    monkeypatch.setattr(session, "get", get)
    monkeypatch.setattr(client, "_browser_login", lambda publisher: opened.append(publisher) or False)
    assert client.login("ieee") is reused
    assert requests_seen == ["https://ieeexplore.ieee.org/"]
    assert opened == ([] if reused else ["ieee"])
    assert client.cookie_status("ieee")["cookie_age_hours"] == 72


def test_ieee_fetch_tries_requested_url_with_saved_session(old_ieee_session, monkeypatch):
    client, _ = old_ieee_session
    session = client._get_session("ieee")
    pdf_url = "https://ieeexplore.ieee.org/stamp/stamp.jsp?arnumber=5339175"
    expected = requests.Response()

    def get(url, **kwargs):
        assert url == pdf_url
        assert set(session.cookies.keys()) == {"legacy", "current"}
        return expected

    monkeypatch.setattr(session, "get", get)
    assert client.fetch(pdf_url) is expected


@pytest.mark.parametrize(("article_text", "outcome"), [
    (IEEE_BANNER, "pdf"),
    ("IEEE Xplore. Sign in to download this article.", "login_required"),
    ("Unable To Load Page", None),
])
def test_ieee_background_download_reuses_session_before_sign_in(
    old_ieee_session, monkeypatch, tmp_path, article_text, outcome,
):
    from scansci_pdf import browser_backend, publisher_strategies

    client, _ = old_ieee_session
    client.config["browser_mode"] = "headless"
    article_url = "https://ieeexplore.ieee.org/document/5339175"
    pdf_url = "https://ieeexplore.ieee.org/stamp/stamp.jsp?arnumber=5339175"
    restored = []
    navigations = []

    class Page(FakePage):
        def on(self, event, handler):
            assert event == "response"
            self.handler = handler

        def goto(self, url, **kwargs):
            self.url = url
            navigations.append(url)
            if url == pdf_url and outcome == "pdf":
                self.handler(SimpleNamespace(
                    headers={"content-type": "application/pdf"}, url=url, status=200,
                    body=lambda: b"%PDF-1.7\n" + b" " * 6000 + b"%%EOF",
                ))

        def title(self):
            return "IEEE Xplore"

        def evaluate(self, script):
            return False

        def content(self):
            return ""

    @contextmanager
    def browser(config, publisher, *, viewport):
        yield SimpleNamespace(add_cookies=restored.extend), Page(article_url, article_text)

    monkeypatch.setattr(browser_backend, "is_available", lambda **kwargs: True)
    monkeypatch.setattr(publisher_strategies, "_visible_browser", browser)
    monkeypatch.setattr("scansci_pdf.sources.carsi.time.sleep", lambda seconds: None)
    result = client.download_via_browser("10.1109/TPWRS.2009.2032231", article_url, tmp_path / "result.pdf")
    assert navigations == [article_url, pdf_url]
    assert {c["name"] for c in restored} == {"legacy", "current"}
    current = next(c for c in restored if c["name"] == "current")
    assert current["expires"] > time.time() and current["secure"] and current["sameSite"] == "Lax"
    if outcome == "pdf":
        assert result["success"] and result["source"] == "CARSI-Browser"
    elif outcome == "login_required":
        assert result["action"] == "login_required"
    else:
        assert result is None


def test_mcp_carsi_force_renews_and_loads_replacement_cookies(monkeypatch, tmp_path):
    from scansci_pdf import server

    config = {"carsi_enabled": True, "carsi_idp_name": "Test University", "carsi_cookie_dir": str(tmp_path)}
    monkeypatch.setattr(server, "load_config", lambda: config)
    opened = []

    def renew(self, publisher):
        opened.append((self, publisher))
        (tmp_path / "ieee.json").write_text(json.dumps([
            {"name": "replacement", "value": "test-only", "domain": "ieeexplore.ieee.org"}
        ]), encoding="utf-8")
        return True

    monkeypatch.setattr(CARSIClient, "_browser_login", renew)
    monkeypatch.setattr(CARSIClient, "_validate_session", lambda *args: pytest.fail("forced login reused old session"))
    assert json.loads(server.scansci_pdf_login(kind="carsi", publisher="ieee", force=True))["success"]
    [(client, publisher)] = opened
    assert publisher == "ieee"
    assert set(client._get_session("ieee").cookies.keys()) == {"replacement"}
    client.close()


@pytest.mark.parametrize("text", [
    "IEEE Xplore Browse Sign In",
    "Access provided by: Sign Out",
    "Access provided by: Huazhong University of Science and Technology Sign In",
])
def test_ieee_public_page_does_not_save_analytics_cookies(monkeypatch, tmp_path, text):
    result, saved = attempt_login(monkeypatch, tmp_path, [FakePage("https://ieeexplore.ieee.org/", text)])
    assert result is False
    assert not saved.exists()


def test_ieee_banner_on_another_host_is_not_login(monkeypatch, tmp_path):
    cookies = [{"name": "_shibsession_test", "value": "test-only", "domain": "idp.example.edu.cn", "path": "/"}]
    result, saved = attempt_login(
        monkeypatch, tmp_path, [FakePage("https://example.test/?next=ieeexplore.ieee.org", IEEE_BANNER)], cookies
    )
    assert result is False
    assert not saved.exists()


def test_ieee_banner_without_any_cookies_is_not_persisted(monkeypatch, tmp_path):
    result, saved = attempt_login(
        monkeypatch, tmp_path, [FakePage("https://ieeexplore.ieee.org/", IEEE_BANNER)], []
    )
    assert result is False
    assert not saved.exists()


def test_dom_timeout_preserves_existing_federated_cookie_detection(monkeypatch, tmp_path):
    class UnavailableBody(FakePage):
        def locator(self, selector):
            raise TimeoutError("test DOM unavailable")

    cookies = [{"name": "_shibsession_test", "value": "test-only", "domain": "ieeexplore.ieee.org", "path": "/"}]
    result, saved = attempt_login(
        monkeypatch, tmp_path, [UnavailableBody("https://ieeexplore.ieee.org/")], cookies
    )
    assert result is True
    assert saved.is_file()


def test_ieee_login_page_with_idp_cookie_still_requires_publisher_access(monkeypatch, tmp_path):
    cookies = [{"name": "sso", "value": "test-only", "domain": "idp.example.edu.cn", "path": "/"}]
    result, saved = attempt_login(
        monkeypatch, tmp_path, [FakePage("https://ieeexplore.ieee.org/servlet/wayf.jsp", "Institution Sign In")], cookies
    )
    assert result is False
    assert not saved.exists()


def test_other_publishers_retain_federated_cookie_detection(monkeypatch, tmp_path):
    cookies = [{"name": "_shibsession_test", "value": "test-only", "domain": "link.springer.com", "path": "/"}]
    result, saved = attempt_login(
        monkeypatch, tmp_path, [FakePage("https://link.springer.com/", "Springer Link")], cookies, "springer"
    )
    assert result is True
    assert saved.is_file()
