"""Seller Central UK (sellercentral.amazon.co.uk) in Chrome without a window (headless), with a saved
sign-in (data/browser/sellercentral-profile/, this project's own: the US project's sign-in is for .com).

Seller Central requires 2-step verification. ``login`` runs in the terminal: it fills the email and
password from .env (SELLERCENTRAL_EMAIL / SELLERCENTRAL_PASSWORD), asks the person for the OTP, ticks
"Don't require OTP on this browser", then opens a Search Query Details page (CHECK_URL) to prove the
session works. Only if SELLERCENTRAL_TOTP_SECRET is set (an authenticator-app key) is the code generated
here. Passwords and codes are never logged.

After signing in, the session is also saved as data/browser/sellercentral-session.json (cookies). Chrome's
profile only works on the machine it was made on; the session file can be copied to another one (the
server), which then starts signed in. It gives access to the account: keep it private, never commit it.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import struct
import time
from pathlib import Path

from .config import Settings
from .exceptions import ConfigurationError, PipelineError
from .logging_config import get_logger

log = get_logger("sellercentral")

HOME_URL = "https://sellercentral.amazon.co.uk/home"
# Seller Central UK's addresses (older accounts are sent to the pan-European one).
HOSTS = ("sellercentral.amazon.co.uk", "sellercentral-europe.amazon.com")
MARKETPLACE_NAME = "United Kingdom"
# Opened after signing in, to prove the session reaches Brand Analytics (any of our ASINs and a past week).
CHECK_URL = ("https://sellercentral.amazon.co.uk/brand-analytics/dashboard/query-detail?view-id=query-detail-asin-view"
             "&asin=B0D5YK4YDH&search-term-freeform=halloween%20decorations&reporting-range=weekly"
             "&weekly-week=2026-10-31&country-id=gb")


class SellerCentralError(PipelineError):
    """Seller Central sign-in needed, or its page is not as expected."""

    exit_code = 4


def _profile_dir(settings: Settings) -> Path:
    return settings.data_dir / "browser" / "sellercentral-profile"


def _open(settings: Settings):
    """Chrome with this project's own profile (not the person's everyday Chrome profile); without a window
    unless SC_HEADLESS=false."""
    from playwright.sync_api import sync_playwright

    profile = _profile_dir(settings)
    profile.mkdir(parents=True, exist_ok=True)
    channel = None if settings.sc_browser_channel == "chromium" else settings.sc_browser_channel
    playwright = sync_playwright().start()
    try:
        context = playwright.chromium.launch_persistent_context(
            str(profile), channel=channel, headless=settings.sc_headless, accept_downloads=True,
            user_agent=_user_agent(playwright, channel) if settings.sc_headless else None,
            viewport={"width": 1440, "height": 900}, args=["--disable-blink-features=AutomationControlled"])
    except Exception:
        playwright.stop()
        raise
    try:
        restore_session(context, settings)
    except (OSError, ValueError, KeyError) as exc:
        log.warning("Seller Central session file not used (%s)", exc)
    return playwright, context


def _user_agent(playwright, channel: str | None) -> str:
    """This Chrome's user agent as a window would send it: headless Chrome calls itself "HeadlessChrome",
    which gives a robot away."""
    browser = playwright.chromium.launch(channel=channel, headless=True)
    try:
        return browser.new_page().evaluate("navigator.userAgent").replace("HeadlessChrome", "Chrome")
    finally:
        browser.close()


def session_file(settings: Settings) -> Path:
    return settings.data_dir / "browser" / "sellercentral-session.json"


def _restored_marker(settings: Settings) -> Path:
    return settings.data_dir / "browser" / ".session-used"


def save_session(context, settings: Settings) -> Path:
    """Save the signed-in session's cookies to session_file (portable, unlike the Chrome profile)."""
    path = session_file(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    context.storage_state(path=str(path))
    _restored_marker(settings).touch()  # our own save is never newer than the profile it came from
    log.info("Seller Central session saved: %s", path)
    return path


def restore_session(context, settings: Settings) -> bool:
    """Load session_file's cookies when this profile has no sign-in yet, or the file was replaced since it was
    last used (a fresh copy from another machine). Otherwise the profile's own, newer sign-in is kept."""
    path, marker = session_file(settings), _restored_marker(settings)
    if not path.is_file():
        return False
    copied_in = not marker.is_file() or path.stat().st_mtime > marker.stat().st_mtime
    if context.cookies(HOME_URL) and not copied_in:
        return False
    context.add_cookies(json.loads(path.read_text(encoding="utf-8"))["cookies"])
    marker.touch()
    log.info("Seller Central session loaded from %s", path)
    return True


def _close(context, playwright) -> None:
    """Close Chrome; if the person already closed the window, there is nothing left to close."""
    try:
        context.close()
    except Exception:
        pass
    playwright.stop()


def _totp(secret: str, at: float | None = None) -> str:
    """RFC 6238 code (30 s, 6 digits, SHA-1), as an authenticator app shows it."""
    key = base64.b32decode(secret.replace(" ", "").upper() + "=" * (-len(secret.replace(" ", "")) % 8))
    counter = int((at or time.time()) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def _signed_in(page) -> bool:
    """On a Seller Central page that is not Amazon's sign-in / OTP form (judged by the path: after
    signing in, the home page's address can still carry "signin" in its query string)."""
    from urllib.parse import urlsplit

    for candidate in page.context.pages:
        parts = urlsplit(candidate.url)
        if (parts.hostname or "").endswith(HOSTS) and not parts.path.startswith("/ap/") \
                and "signin" not in parts.path.lower():
            return True
    return False


def _fill_if_present(page, selector: str, value: str, timeout_ms: int = 4000) -> bool:
    try:
        page.wait_for_selector(selector, state="visible", timeout=timeout_ms)
    except Exception:
        return False
    page.fill(selector, value)
    return True


def _click_if_present(page, selector: str, timeout_ms: int = 3000) -> bool:
    try:
        page.wait_for_selector(selector, state="visible", timeout=timeout_ms)
    except Exception:
        return False
    page.click(selector)
    return True


def _screenshot(settings: Settings, page, name: str) -> Path | None:
    """What the hidden browser shows, for the error message."""
    shot = settings.data_dir / "screenshots" / f"sellercentral_{name}_{dt.datetime.now():%Y%m%d_%H%M%S}.png"
    try:
        shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(shot), full_page=True)
    except Exception:
        return None
    return shot


def forget_sign_in(settings: Settings) -> list[Path]:
    """Delete this project's saved Seller Central sign-in (browser profile, session file and its marker), so the
    next --sc-login starts from Amazon's empty sign-in form. What was removed."""
    import shutil

    removed = []
    for path in (_profile_dir(settings), session_file(settings), _restored_marker(settings)):
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
        else:
            continue
        removed.append(path)
    return removed


def login(settings: Settings, fresh: bool = False) -> tuple[str, int]:
    """One-time sign-in in the terminal (OTP typed by the person); then CHECK_URL must show its table.
    The session is saved. Returns the check page's address and its number of competitor rows. ``fresh``: forget
    the saved sign-in first."""
    if fresh:
        for path in forget_sign_in(settings):
            log.info("Removed the saved sign-in: %s", path)
    playwright, context = _open(settings)
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(HOME_URL, wait_until="domcontentloaded")
        _settle(page)
        if not _signed_in(page):
            _terminal_sign_in(settings, page)
        log.info("Seller Central signed in (%s)", page.url.split("?")[0])
        save_session(context, settings)
        rows = check_page(settings, page)
        save_session(context, settings)  # with what opening Brand Analytics added
        return page.url, rows
    finally:
        _close(context, playwright)


def check_page(settings: Settings, page, url: str = CHECK_URL) -> int:
    """Open a Search Query Details page and read it exactly as the scraping does; the number of competitor
    rows. What the page showed is kept in data/screenshots/ (screenshot and captured text) either way."""
    from urllib.parse import parse_qs, urlsplit

    from .competitors import _CAPTURE_JS, has_table, parse_capture

    query = parse_qs(urlsplit(url).query)
    for _ in range(2):  # right after signing in, Seller Central may first land on Home
        page.goto(url, wait_until="domcontentloaded")
        _settle(page)
        if page.url.split("?")[0] == url.split("?")[0]:
            break
    try:
        page.wait_for_function("""() => /Access Required|Product Title|No data|no results/i
                                      .test(document.body.innerText)""", timeout=45000)
    except Exception:
        pass
    _settle(page, 15000)
    data = page.evaluate(_CAPTURE_JS)
    data.update(asin=query["asin"][0], search_query=query["search-term-freeform"][0])
    shot = _screenshot(settings, page, "check")
    captured = shot.with_suffix(".json") if shot else None
    if captured:
        captured.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("Seller Central check page: %s, %s", shot, captured)
    if "access required" in " ".join(data["pageText"]).lower():
        raise SellerCentralError(f"signed in, but Brand Analytics shows 'Access Required' for this user; "
                                 f"screenshot: {shot}")
    if not has_table(data["rows"]):
        raise SellerCentralError(f"signed in, but the Search Query Details table did not show (on "
                                 f"{page.url.split('?')[0]}); screenshot: {shot}, page text: {captured}")
    try:
        return len(parse_capture(data)["competitors"])
    except (ValueError, StopIteration) as exc:
        raise SellerCentralError(f"signed in and the table shows, but it could not be read ({str(exc) or 'no table rows'})"
                                 f"; the session is saved. Page text for fixing the reader: {captured}") from None


def _settle(page, timeout_ms: int = 30000) -> None:
    """Wait until Seller Central stops loading (redirects, account selection, the page's scripts)."""
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass
    time.sleep(2)


# Amazon has two sign-in pages: the classic one (#ap_email) and the newer one (#ap_email_login).
EMAIL_FIELDS = ("#ap_email", "#ap_email_login", "input[type=email]", "input[name=email]")
PASSWORD_FIELDS = ("#ap_password", "input[type=password][name=password]", "input[type=password]")


def _fill_first(page, selectors: tuple[str, ...], value: str, timeout_ms: int) -> str | None:
    """Fill the first of ``selectors`` that is visible (waiting up to ``timeout_ms`` for any); its selector."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        for selector in selectors:
            try:
                loc = page.locator(selector)
                for i in range(loc.count()):
                    if loc.nth(i).is_visible():
                        loc.nth(i).fill(value)
                        return selector
            except Exception:
                continue
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def _choose_add_account(page) -> None:
    """A "Choose an account" list of remembered accounts: use "Add account" for a clean email/password form."""
    for selector in ("#ap-account-switcher-container a:has-text('Add account')", "a:has-text('Add account')",
                     "a:has-text('Use another account')"):
        if _click_if_present(page, selector, 1500):
            _settle(page)
            return


OTP_DEVICE_RADIOS = "input[name='otpDeviceContext']"
OTP_SEND_BUTTONS = ("#auth-send-code", "input#auth-send-code", "form#auth-select-device-form input[type=submit]",
                    "button:has-text('Send OTP')", "input[type=submit][value*='OTP' i]")


def _choose_otp_device(page) -> bool:
    """Amazon's "Where should we send the One Time Password?" page (/ap/mfa/new-otp), shown to a new machine:
    pick the phone (asked in the terminal when there is more than one) and press Send OTP. False if not shown."""
    if "/ap/mfa/new-otp" not in page.url and not page.locator(OTP_DEVICE_RADIOS).count():
        return False
    radios = page.locator(OTP_DEVICE_RADIOS)
    count = radios.count()
    if count > 1:
        labels = []
        for i in range(count):
            try:
                labels.append(" ".join(radios.nth(i).locator("xpath=ancestor::label[1]").inner_text().split()))
            except Exception:
                labels.append(f"option {i + 1}")
        print("Amazon asks where to send the OTP:")
        for i, label in enumerate(labels, 1):
            print(f"  {i}. {label}")
        answer = input(f"Choose 1-{count} [1]: ").strip() or "1"
        choice = int(answer) - 1 if answer.isdigit() and 1 <= int(answer) <= count else 0
        radios.nth(choice).check()
    elif count == 1:
        radios.first.check()
    for selector in OTP_SEND_BUTTONS:
        if _click_if_present(page, selector, 2000):
            log.info("Seller Central: OTP requested (%s)", selector)
            _settle(page)
            return True
    raise SellerCentralError(f"Amazon asks where to send the OTP, but its Send button was not found (on "
                             f"{page.url.split('?')[0]})")


def _terminal_sign_in(settings: Settings, page) -> None:
    """Email and password from .env; the OTP from the person at the terminal; the account picker by name."""
    if not (settings.sc_email and settings.sc_password):
        raise ConfigurationError("set SELLERCENTRAL_EMAIL and SELLERCENTRAL_PASSWORD (or AMAZON_*) in .env")
    _choose_add_account(page)
    email = _fill_first(page, EMAIL_FIELDS, settings.sc_email, 15000)
    if email and not _click_if_present(page, "#continue", 3000):
        page.press(email, "Enter")
    password = _fill_first(page, PASSWORD_FIELDS, settings.sc_password, 15000)
    if password:
        _click_if_present(page, "input[name=rememberMe]", 1000)
        if not _click_if_present(page, "#signInSubmit", 3000):
            page.press(password, "Enter")
    _settle(page)
    _choose_otp_device(page)
    for _ in range(3):
        if not _fill_if_present(page, "#auth-mfa-otpcode", "", 15000):
            break
        code = (_totp(settings.sc_totp_secret) if settings.sc_totp_secret
                else input("Seller Central OTP (sent to your phone / authenticator): ").strip())
        page.fill("#auth-mfa-otpcode", code)
        _click_if_present(page, "#auth-mfa-remember-device", 1000)
        _click_if_present(page, "#auth-signin-button")
        _settle(page)
        if "/ap/mfa" not in page.url:
            break
        print("That code was not accepted; try again.")
    _settle(page)
    if "account-switcher" in page.url or page.locator("text=Select an account").count():
        try:  # Econour / United Kingdom, as in the browser
            page.get_by_text("Econour", exact=False).first.click()
            page.get_by_text(MARKETPLACE_NAME, exact=False).first.click()
            _click_if_present(page, "button:has-text('Select account')", 5000)
        except Exception:
            print("Could not choose the account by itself; the screenshot shows the page.")
    if not _signed_in(page):
        raise SellerCentralError(f"sign-in did not reach Seller Central (on {page.url.split('?')[0]}){_amazon_says(page)}"
                                 f"; screenshot: {_screenshot(settings, page, 'signin')}")


def _amazon_says(page) -> str:
    """Amazon's message on a sign-in page that did not go through (wrong password, captcha, ...), if any."""
    texts = []
    for selector in ("#auth-error-message-box", "#auth-warning-message-box", ".a-alert-content",
                     "#auth-captcha-image-container", "#captchacharacters", "form[name=signIn] h1", "h1", "h4"):
        try:
            loc = page.locator(selector)
            for i in range(min(loc.count(), 3)):
                if loc.nth(i).is_visible():
                    text = " ".join(loc.nth(i).inner_text().split())
                    if selector in ("#auth-captcha-image-container", "#captchacharacters"):
                        text = text or "a captcha (type the characters) is shown"
                    if text and text not in texts:
                        texts.append(text)
        except Exception:
            continue
    return f"; Amazon says: {' | '.join(texts)[:400]}" if texts else ""
