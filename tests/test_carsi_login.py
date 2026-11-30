"""CARSI must save verified IEEE access, including login pages and new tabs."""

from types import SimpleNamespace
import json
import os
import time

import pytest

from scansci_pdf import browser_login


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
        "cookie_age_hours": 25.0, "http_cookie_fresh": False,
    }
    assert status["publishers"]["sciencedirect"]["cookie_state"] == "missing"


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
