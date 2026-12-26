"""The saved Seller Central session: written after sign-in, loaded where the profile has no sign-in."""
from __future__ import annotations

import json
import os

from app import config, sellercentral
from app.sellercentral import restore_session, save_session, session_file

COOKIE = {"name": "at-acbuk", "value": "token", "domain": ".amazon.co.uk", "path": "/", "expires": -1,
          "httpOnly": True, "secure": True, "sameSite": "Lax"}


class FakeContext:
    """The parts of a Playwright browser context the session code uses."""

    def __init__(self, cookies=()):
        self.jar = list(cookies)

    def storage_state(self, path):
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"cookies": self.jar, "origins": []}, handle)

    def cookies(self, urls=None):
        return list(self.jar)

    def add_cookies(self, cookies):
        self.jar += cookies


def test_the_session_is_saved_and_signs_in_a_new_profile():
    settings = config.load_settings()
    path = save_session(FakeContext([COOKIE]), settings)
    assert path == session_file(settings) and json.loads(path.read_text(encoding="utf-8"))["cookies"] == [COOKIE]
    os.utime(path, (path.stat().st_mtime + 10,) * 2)  # as if copied to the server afterwards
    fresh = FakeContext()
    assert restore_session(fresh, settings) and fresh.jar == [COOKIE]


def test_the_profiles_own_sign_in_is_not_replaced_by_its_own_older_save():
    settings = config.load_settings()
    save_session(FakeContext([COOKIE]), settings)
    newer = FakeContext([{**COOKIE, "value": "rotated"}])
    assert not restore_session(newer, settings) and newer.jar[0]["value"] == "rotated"


def test_without_a_session_file_nothing_changes():
    context = FakeContext()
    assert not restore_session(context, config.load_settings()) and context.jar == []


class _Radios:
    def __init__(self, page, n):
        self.page, self.n = page, n

    def count(self):
        return self.n

    def nth(self, i):
        page = self.page

        class Radio:
            def check(self):
                page.checked = i

            def locator(self, _):
                class Label:
                    def inner_text(self):
                        return f"Text +44 ***{i}"
                return Label()
        return Radio()

    @property
    def first(self):
        return self.nth(0)


class _OtpChoicePage:
    """Amazon's /ap/mfa/new-otp page with ``n`` phones and a Send OTP button."""

    def __init__(self, n):
        self.url = "https://sellercentral.amazon.co.uk/ap/mfa/new-otp?x=1"
        self.n, self.checked, self.clicked = n, None, []

    def locator(self, selector):
        return _Radios(self, self.n)

    def wait_for_selector(self, selector, state="visible", timeout=0):
        if selector != "#auth-send-code":
            raise TimeoutError(selector)

    def click(self, selector):
        self.clicked.append(selector)

    def wait_for_load_state(self, *a, **k):
        pass


def test_the_where_to_send_the_otp_page_is_answered(monkeypatch):
    monkeypatch.setattr(sellercentral.time, "sleep", lambda s: None)
    page = _OtpChoicePage(1)
    assert sellercentral._choose_otp_device(page) is True
    assert page.checked == 0 and page.clicked == ["#auth-send-code"]

    page = _OtpChoicePage(2)
    monkeypatch.setattr("builtins.input", lambda prompt: "2")
    assert sellercentral._choose_otp_device(page) is True and page.checked == 1


def test_no_otp_choice_page_means_nothing_to_do():
    page = _OtpChoicePage(0)
    page.url = "https://sellercentral.amazon.co.uk/ap/mfa?x=1"
    assert sellercentral._choose_otp_device(page) is False
