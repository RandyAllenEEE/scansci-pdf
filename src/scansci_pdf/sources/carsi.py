"""CARSI (Shibboleth/SAML) federated authentication for publisher access.

Provides institutional login through CARSI federation, supporting
publishers like Elsevier, Springer Nature, Wiley, ACS, etc.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from ..browser_cookies import _is_cookie_valid
from ..config import DATA_DIR, carsi_cookie_directory
from ..log import get_logger
from ..publisher_strategies import (
    _IDP_MAP,
    _AUTH_KEYWORDS,
    _AUTH_TITLES,
    _INSTITUTION_SEARCH_SELECTORS,
    _SSO_LINK_FINDER_JS,
    _INSTITUTION_CLICK_JS,
)

log = get_logger()

_PUBLISHER_CONFIGS_FILE = DATA_DIR / "publisher_carsi.json"
_PKG_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_PKG_PUBLISHER_CONFIGS_FILE = _PKG_DATA_DIR / "publisher_carsi.json"


@dataclass
class PublisherCARSIConfig:
    name: str
    domains: list[str]
    login_url: str
    search_selector: str
    result_selector: str
    success_url_pattern: str
    pdf_pattern: str


def _load_publisher_configs() -> dict[str, PublisherCARSIConfig]:
    # Try package data first, then user data dir
    config_file = _PKG_PUBLISHER_CONFIGS_FILE if _PKG_PUBLISHER_CONFIGS_FILE.exists() else _PUBLISHER_CONFIGS_FILE
    if not config_file.exists():
        return {}
    data = json.loads(config_file.read_text(encoding="utf-8"))
    configs = {}
    for key, val in data.items():
        configs[key] = PublisherCARSIConfig(**val)
    return configs


def _on_publisher_domain(url: str, domains: list[str]) -> bool:
    hostname = urlparse(url).hostname or ""
    return any(hostname == domain or hostname.endswith("." + domain) for domain in domains)


def detect_publisher(url: str) -> str | None:
    """Detect publisher key from a URL."""
    configs = _load_publisher_configs()
    for key, cfg in configs.items():
        if _on_publisher_domain(url, cfg.domains):
            return key
    return None


def _read_cookie_file(path: Path) -> list[Any]:
    cookies = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cookies, list) or not cookies:
        raise ValueError("Expected a nonempty list of cookies")
    return cookies


def _usable_cookies(cookies: list[Any], now: float) -> list[dict[str, Any]]:
    return [
        cookie for cookie in cookies
        if isinstance(cookie, dict)
        and all(isinstance(cookie.get(field), str) for field in ("name", "value", "domain"))
        and cookie["name"] and cookie["domain"] and _is_cookie_valid(cookie, now)
    ]


def _ieee_sign_in_required(page: Any, domains: list[str]) -> bool:
    from ..browser_login import has_ieee_access_banner

    try:
        url = page.url
        if not _on_publisher_domain(url, domains):
            return False
        body = page.locator("body").inner_text(timeout=1500)
        if has_ieee_access_banner(body):
            return False
        return urlparse(url).path.lower() == "/servlet/wayf.jsp" or bool(re.search(
            r"sign\s+in\s+to\s+(?:access|view|download)|purchase\s+this\s+article|access\s+through\s+your\s+institution",
            body, re.IGNORECASE,
        ))
    except Exception:
        return False


class CARSIClient:
    """Manages CARSI/Shibboleth federated authentication with academic publishers."""

    _login_lock = threading.Lock()

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self._sessions: dict[str, requests.Session] = {}
        self._publisher_configs = _load_publisher_configs()
        self._cookie_dir = carsi_cookie_directory(config)

    def _cookie_path(self, publisher: str) -> Path:
        return self._cookie_dir / f"{publisher}.json"

    def cookie_status(self, publisher: str) -> dict[str, Any]:
        """Inspect the local file without contacting the publisher."""
        path = self._cookie_path(publisher)
        result: dict[str, Any] = {"cookie_file": str(path), "has_cookies": False, "cookie_state": "missing"}
        try:
            now = time.time()
            age = max(0.0, (now - path.stat().st_mtime) / 3600)
            result.update(has_cookies=True, cookie_age_hours=round(age, 2))
            cookies = _usable_cookies(_read_cookie_file(path), now)
            result["cookie_state"] = "saved" if cookies else "unusable"
        except FileNotFoundError:
            result = {"cookie_file": str(path), "has_cookies": False, "cookie_state": "missing"}
        except (OSError, ValueError, TypeError):
            result["cookie_state"] = "invalid"
        return result

    def _saved_cookies(self, publisher: str) -> list[dict[str, Any]]:
        try:
            return _usable_cookies(_read_cookie_file(self._cookie_path(publisher)), time.time())
        except (OSError, ValueError):
            return []

    def _get_session(self, publisher: str) -> requests.Session:
        if publisher not in self._sessions:
            sess = requests.Session()
            sess.trust_env = False
            sess.headers.update({
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            })
            self._sessions[publisher] = sess
        return self._sessions[publisher]

    def login(self, publisher: str, force: bool = False) -> bool:
        """Ensure we have a valid CARSI session for the given publisher."""
        with self._login_lock:
            if not force and self._restore_http_cookies(publisher) and self._validate_session(publisher):
                log.info(f"   [CARSI] Loaded saved cookies for {publisher}")
                return True
            log.info(f"   [CARSI] No valid session for {publisher}. Opening browser...")
            if not self._browser_login(publisher):
                return False
            self._restore_http_cookies(publisher)
            return True

    def fetch(self, url: str, **kwargs) -> requests.Response | None:
        """Fetch a URL using CARSI-authenticated session."""
        publisher = detect_publisher(url)
        if not publisher:
            return None

        if publisher == "ieee":
            # Try the requested resource before asking for a browser login.
            self._restore_http_cookies(publisher)
        elif not self.login(publisher):
            return None

        sess = self._get_session(publisher)
        kwargs.setdefault("timeout", 30)
        kwargs.setdefault("allow_redirects", True)
        try:
            return sess.get(url, **kwargs)
        except requests.RequestException as e:
            log.warning(f"   [CARSI] Fetch failed: {e}")
            return None

    def download_via_browser(self, doi: str, article_url: str, output_path: Path) -> dict[str, Any] | None:
        """Download PDF via the browser backend with CARSI auth."""
        return self._download_via_browser(doi, article_url, output_path)

    def _download_via_browser(self, doi: str, article_url: str, output_path: Path) -> dict[str, Any] | None:
        """Download PDF via the browser backend with CARSI auth. Single session: login + download."""
        publisher = detect_publisher(article_url)
        if not publisher:
            return None
        cfg = self._publisher_configs.get(publisher)
        if not cfg:
            return None

        try:
            from ..browser_backend import launch  # noqa: F401
            from ..browser_backend import is_available as _browser_backend_available
            if not _browser_backend_available(config=self.config):
                log.info("   [CARSI-Browser] no browser backend available")
                return None
        except ImportError:
            log.info("   [CARSI-Browser] no browser backend available")
            return None

        idp_name = self.config.get("carsi_idp_name", "")
        if not idp_name:
            log.info("   [CARSI-Browser] No carsi_idp_name configured")
            return None

        idp_en = _IDP_MAP.get(idp_name, idp_name)

        from ..pdf_utils import fail, is_pdf_file, success as _success

        # Serialize browser opens across threads — only one browser at a time
        with self._login_lock:
            log.info(f"   [CARSI-Browser] Opening browser for {publisher}...")
            try:
                from ..publisher_strategies import _visible_browser, _save_all_cookie_formats

                with _visible_browser(self.config, publisher, viewport=None) as (context, page):
                    def _try_save_captured() -> dict[str, Any] | None:
                        """If a PDF was captured, save and validate it."""
                        if captured_pdf:
                            output_path.parent.mkdir(parents=True, exist_ok=True)
                            output_path.write_bytes(captured_pdf[-1])
                            if is_pdf_file(output_path):
                                return _success(doi, output_path, "CARSI-Browser")
                        return None

                    # Restore saved cookies if any (supplements persistent profile)
                    cookies = self._saved_cookies(publisher)
                    if cookies:
                        try:
                            pw_cookies = []
                            for cookie in cookies:
                                restored = {key: cookie[key] for key in ("name", "value", "domain")}
                                restored["path"] = cookie.get("path") or "/"
                                for key in ("secure", "httpOnly", "sameSite"):
                                    if key in cookie:
                                        restored[key] = cookie[key]
                                expiry = cookie.get("expires")
                                if isinstance(expiry, (int, float)) and expiry > 0:
                                    restored["expires"] = expiry
                                pw_cookies.append(restored)
                            context.add_cookies(pw_cookies)
                            log.info(f"   [CARSI-Browser] Restored {len(pw_cookies)} cookies from file")
                        except Exception:
                            pass

                    # Capture PDF from network
                    captured_pdf = []
                    def on_response(response):
                        try:
                            ct = response.headers.get("content-type", "")
                            url = response.url
                            is_pdf_ct = "pdf" in ct.lower() or "octet-stream" in ct.lower()
                            is_pdf_url = url.lower().endswith(".pdf") or "/pdfdirect/" in url or "/doi/pdf/" in url
                            if not (is_pdf_ct or is_pdf_url):
                                return
                            if response.status >= 400:
                                return
                            body = response.body()
                            if len(body) > 5000 and body.startswith(b"%PDF-"):
                                captured_pdf.append(body)
                                log.info(f"   [CARSI-Browser] PDF captured: {len(body)} bytes")
                        except Exception:
                            pass
                    page.on("response", on_response)

                    # Step 1: Navigate to article page first (gets Cloudflare clearance)
                    log.info(f"   [CARSI-Browser] Loading article: {article_url[:60]}")
                    try:
                        page.goto(article_url, wait_until="domcontentloaded", timeout=60000)
                        time.sleep(5)
                    except Exception:
                        pass

                    title = page.title()
                    url = page.url
                    log.info(f"   [CARSI-Browser] Page: '{title[:40]}' {url[:60]}")

                    # Wait for Cloudflare challenge to resolve (visible stealth browser can pass it)
                    from ..network import is_cloudflare_challenge
                    for _cf_wait in range(12):
                        if is_cloudflare_challenge(page.title() or ""):
                            log.info(f"   [CARSI-Browser] Cloudflare challenge detected, waiting... ({_cf_wait+1}/12)")
                            time.sleep(5)
                        else:
                            break
                    else:
                        log.info("   [CARSI-Browser] Cloudflare challenge did not resolve")

                    ieee_sign_in_required = publisher == "ieee" and _ieee_sign_in_required(page, cfg.domains)

                    # Step 1b: Check if restored cookies already grant access
                    has_cookies = bool(cookies)
                    needs_login = False
                    try:
                        needs_login = page.evaluate("""
                            () => {
                                if (!document.body) return true;
                                const body = (document.body.innerText || '').toLowerCase();
                                const hasPaywall = body.includes('purchase') || body.includes('subscribe')
                                    || body.includes('access through your institution')
                                    || body.includes('sign in to access')
                                    || body.includes('buy this article');
                                const hasPdf = !!document.querySelector('a[href*="pdf"], a[href*="download"], iframe[src*="pdf"]');
                                return hasPaywall && !hasPdf;
                            }
                        """)
                    except Exception as _e:
                        log.info(f"   [CARSI-Browser] paywall check error (likely Cloudflare): {_e}")
                        needs_login = True

                    # Even if page looks accessible, verify cookies work by
                    # trying a quick pdfft probe. ScienceDirect may accept
                    # expired cookies without showing a paywall, but return
                    # HTML instead of PDF for /pdfft requests.
                    cookies_valid = False
                    if has_cookies and not needs_login:
                        pii_from_url = ""
                        _pm = re.search(r"pii/([A-Z0-9]+)", page.url)
                        if _pm:
                            pii_from_url = _pm.group(1)
                        if pii_from_url:
                            try:
                                probe_ok = page.evaluate(f"""
                                    (async () => {{
                                        try {{
                                            const r = await fetch('/science/article/pii/{pii_from_url}/pdfft',
                                                {{credentials: 'include', headers: {{'Accept': 'application/pdf'}}}});
                                            const ct = r.headers.get('content-type') || '';
                                            return r.ok && ct.includes('pdf');
                                        }} catch(e) {{ return false; }}
                                    }})()
                                """)
                                cookies_valid = bool(probe_ok)
                                if cookies_valid:
                                    log.info("   [CARSI-Browser] Cookie probe OK, skipping login")
                                else:
                                    log.info("   [CARSI-Browser] Cookie probe failed, re-login needed")
                            except Exception:
                                log.info("   [CARSI-Browser] Cookie probe error, will re-login")

                    # IEEE can use the saved browser session on the article
                    # itself. Interactive sign-in is handled by the login tool.
                    if publisher != "ieee" and not cookies_valid:
                        # Step 2: Navigate to "Institutional login" link on article page
                        sso_href = page.evaluate(_SSO_LINK_FINDER_JS)
                        if sso_href:
                            log.info(f"   [CARSI-Browser] Navigating to SSO: {sso_href[:80]}")
                            try:
                                page.goto(sso_href, wait_until="domcontentloaded", timeout=30000)
                            except Exception:
                                pass
                        else:
                            log.info("   [CARSI-Browser] No SSO link found, trying direct login URL...")
                            try:
                                page.goto(cfg.login_url, wait_until="domcontentloaded", timeout=30000)
                            except Exception:
                                pass

                        time.sleep(8)

                        # Step 3: Search for institution in the WAYF page
                        search_input = page.query_selector('#searchInstitution')
                        if not search_input:
                            for sel in _INSTITUTION_SEARCH_SELECTORS[1:]:  # skip #searchInstitution (already tried)
                                search_input = page.query_selector(sel)
                                if search_input:
                                    break

                        if search_input:
                            search_input.fill(idp_en)
                            time.sleep(3)
                            log.info(f"   [CARSI-Browser] Searched for '{idp_en}'")

                            # Click matching institution
                            clicked = page.evaluate(_INSTITUTION_CLICK_JS, idp_en)
                            if clicked:
                                log.info(f"   [CARSI-Browser] Selected: {clicked}")
                                time.sleep(5)
                            else:
                                search_input.press("Enter")
                                time.sleep(3)
                        else:
                            log.info("   [CARSI-Browser] No institution search box found")

                        # Step 4: Wait for CAS login
                        _ak = _AUTH_KEYWORDS
                        _at = _AUTH_TITLES

                        url = page.url
                        title = page.title()
                        if any(x in url.lower() for x in _ak) or any(x in title for x in _at):
                            log.info("   [CARSI-Browser] CAS login required. Please log in...")
                            for i in range(100):
                                time.sleep(3)
                                try:
                                    title = page.title()
                                    url = page.url
                                except Exception:
                                    return None
                                is_auth = any(x in title for x in _at)
                                is_auth_url = any(x in url.lower() for x in _ak)
                                if not is_auth and not is_auth_url:
                                    # Login success - save cookies in all formats + bridge to browser
                                    try:
                                        cookies = context.cookies()
                                        _save_all_cookie_formats(cookies, publisher, self.config)
                                    except Exception:
                                        pass
                                    break
                            else:
                                log.info("   [CARSI-Browser] Login timed out")
                                return None
                        else:
                            log.info("   [CARSI-Browser] Already authenticated")

                        # Return to the article after the authentication navigation.
                        time.sleep(2)
                        log.info(f"   [CARSI-Browser] Navigating to article: {article_url[:60]}")
                        try:
                            page.goto(article_url, wait_until="domcontentloaded", timeout=30000)
                            time.sleep(5)
                        except Exception:
                            pass

                    # Check for PDF via network capture
                    saved = _try_save_captured()
                    if saved:
                        return saved

                    # Step 6: Try direct PDF URL
                    pii_match = re.search(r"pii/([A-Z0-9]+)", page.url)
                    pii_value = pii_match.group(1) if pii_match else ""
                    art_match = re.search(r"/document/(\d+)", page.url)
                    article_id = art_match.group(1) if art_match else ""
                    doi_suffix = doi.split("/", 1)[1] if "/" in doi else ""
                    pdf_pattern = (
                        cfg.pdf_pattern.replace("{doi}", doi)
                        .replace("{pii}", pii_value)
                        .replace("{article_id}", article_id)
                        .replace("{doi_suffix}", doi_suffix)
                    )
                    if pdf_pattern and not pdf_pattern.startswith("http"):
                        pdf_url = f"https://{cfg.domains[0]}{pdf_pattern}"
                    else:
                        pdf_url = pdf_pattern

                    # A leftover "{...}" means a placeholder we could not fill
                    # (e.g. {article_id} on a non-IEEE page) — the URL would be
                    # sent with literal braces and fail downstream (#54).
                    if pdf_url and "{" not in pdf_url:
                        log.info(f"   [CARSI-Browser] Trying PDF: {pdf_url[:80]}")
                        captured_pdf.clear()
                        try:
                            page.goto(pdf_url, wait_until="commit", timeout=30000)
                            time.sleep(5)
                        except Exception:
                            pass
                        saved = _try_save_captured()
                        if saved:
                            return saved

                    # Step 7: Find PDF link in HTML
                    from ..pdf_utils import extract_pdf_url_from_html
                    html = page.content()
                    found_pdf = extract_pdf_url_from_html(html, page.url)
                    if found_pdf:
                        log.info(f"   [CARSI-Browser] Found PDF link: {found_pdf[:80]}")
                        captured_pdf.clear()
                        try:
                            page.goto(found_pdf, wait_until="commit", timeout=30000)
                            time.sleep(5)
                        except Exception:
                            pass
                        saved = _try_save_captured()
                        if saved:
                            return saved

                    # Step 8: Click PDF button
                    click_result = page.evaluate("""
                        () => {
                            const links = document.querySelectorAll('a');
                            for (const a of links) {
                                const href = (a.getAttribute('href') || '').toLowerCase();
                                const text = (a.innerText || '').toLowerCase();
                                if ((href.includes('pdf') || href.includes('download')) && !href.includes('supplement')) {
                                    if (text.includes('pdf') || text.includes('download')) {
                                        a.click();
                                        return a.href;
                                    }
                                }
                            }
                            return null;
                        }
                    """)
                    if click_result:
                        log.info(f"   [CARSI-Browser] Clicked: {str(click_result)[:80]}")
                        time.sleep(8)
                        saved = _try_save_captured()
                        if saved:
                            return saved

                    log.info(f"   [CARSI-Browser] No PDF found. Title: {page.title()[:40]} URL: {page.url[:60]}")
                    if publisher == "ieee" and (
                        ieee_sign_in_required or _ieee_sign_in_required(page, cfg.domains)
                    ):
                        return fail(doi, "IEEE Xplore requests institutional sign-in",
                                    error_type="paywall", action="login_required")
                    return None

            except Exception as e:
                log.info(f"   [CARSI-Browser] Error: {e}")
                return None

    def _find_downloaded_pdf(self, download_dir: str, doi: str) -> Path | None:
        """Check download directory for recently downloaded PDF files."""
        dir_path = Path(download_dir)
        if not dir_path.exists():
            return None
        now = time.time()
        for f in dir_path.iterdir():
            if f.suffix.lower() == ".pdf" and (now - f.stat().st_mtime) < 30:
                try:
                    if f.stat().st_size > 1000:
                        return f
                except OSError:
                    pass
        return None

    def _restore_http_cookies(self, publisher: str) -> bool:
        cookies = self._saved_cookies(publisher)
        sess = self._get_session(publisher)
        sess.cookies.clear()
        for cookie in cookies:
            expiry = cookie.get("expires")
            sess.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=cookie["domain"],
                path=cookie.get("path") or "/",
                expires=int(expiry) if isinstance(expiry, (int, float)) and expiry > 0 else None,
                secure=cookie.get("secure") is True,
            )
        return bool(cookies)

    def _validate_session(self, publisher: str) -> bool:
        cfg = self._publisher_configs.get(publisher)
        if not cfg:
            return False
        sess = self._get_session(publisher)

        # Check the publisher's current response.
        try:
            test_url = f"https://{cfg.domains[0]}/"
            with sess.get(test_url, timeout=15, allow_redirects=True) as resp:
                if resp.status_code != 200 or not _on_publisher_domain(resp.url, cfg.domains):
                    return False
                if publisher == "ieee":
                    from bs4 import BeautifulSoup
                    from ..browser_login import has_ieee_access_banner

                    return has_ieee_access_banner(BeautifulSoup(resp.text, "html.parser").get_text(" ", strip=True))
                sso_keywords = ("wayf", "shibboleth", "saml", "idp.bayern", "passport")
                return not any(keyword in resp.url.lower() for keyword in sso_keywords)
        except requests.RequestException:
            return False

    def _browser_login(self, publisher: str) -> bool:
        """Login via CARSI using browser."""
        cfg = self._publisher_configs.get(publisher)
        if not cfg:
            log.error(f"   [CARSI] Unknown publisher: {publisher}")
            return False

        try:
            from ..browser_login import carsi_login
            return carsi_login(publisher, self.config, login_url=cfg.login_url, domains=cfg.domains)
        except Exception as exc:
            log.error(f"   [CARSI] browser login failed: {exc}")
            return False

    def _extract_chrome_cookies(self, publisher: str) -> None:
        """Try to extract cookies from Chrome's cookie database."""
        cfg = self._publisher_configs.get(publisher)
        if not cfg:
            return

        cookie_paths = [
            Path.home() / "AppData/Local/Google/Chrome/User Data/Default/Cookies",
            Path.home() / "AppData/Local/Google/Chrome/User Data/Default/Network/Cookies",
        ]

        for cookie_path in cookie_paths:
            if not cookie_path.exists():
                continue
            try:
                import shutil
                import sqlite3
                self._cookie_dir.mkdir(parents=True, exist_ok=True)
                tmp_cookie = self._cookie_dir / "chrome_cookies_tmp.db"
                shutil.copy2(cookie_path, tmp_cookie)

                conn = sqlite3.connect(str(tmp_cookie))
                cursor = conn.cursor()

                cookies = []
                for domain in cfg.domains:
                    cursor.execute(
                        "SELECT name, value, host_key, path FROM cookies WHERE host_key LIKE ?",
                        (f"%{domain}%",),
                    )
                    cookies.extend(cursor.fetchall())
                conn.close()
                tmp_cookie.unlink(missing_ok=True)

                if cookies:
                    cookie_file = self._cookie_path(publisher)
                    cookie_data = [
                        {"name": n, "value": v, "domain": h, "path": p}
                        for n, v, h, p in cookies
                    ]
                    cookie_file.write_text(
                        json.dumps(cookie_data, indent=2, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    log.info(f"   [CARSI] Extracted {len(cookie_data)} cookies from Chrome")
                    return
            except Exception as e:
                log.warning(f"   [CARSI] Chrome cookie extraction failed: {e}")

    def close(self):
        for sess in self._sessions.values():
            sess.close()
        self._sessions.clear()
