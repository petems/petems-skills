"""Browser-boundary error mapping and the download size cap, with stub browsers."""

from __future__ import annotations

from patchright.async_api import Error as PlaywrightError
import pytest
from skill_browser.errors import ApiError, PdfInvalidError

from tfl_statement.contract import Card, Period
from tfl_statement.site import TflAccount, read_capped

CARD = Card(id="0123456789abcdef0123456789abcdef", last4="4321", label="ending in 4321")
NOV = Period(value="11|2026", month="November", year=2026, current=False)


class StubPage:
    async def evaluate(self, *_args, **_kwargs):
        raise PlaywrightError("Target page, context or browser has been closed")


class StubBrowser:
    def __init__(self, closed: bool) -> None:
        self.closed = closed
        self._page = StubPage()

    @property
    def page(self):
        # BrowserManager.page raises browser_closed once the window is gone.
        if self.closed:
            raise ApiError(
                "The browser window was closed mid-run.", code="browser_closed"
            )
        return self._page


@pytest.mark.parametrize(
    ("closed", "code"), [(True, "browser_closed"), (False, "browser_error")]
)
async def test_csv_fetch_browser_failure_is_typed(closed, code):
    browser = StubBrowser(closed=False)
    account = TflAccount(browser)
    page = account.page  # taken while open, as csv_days does
    browser.closed = closed

    async def failing(*_a, **_k):
        raise PlaywrightError("Target page, context or browser has been closed")

    page.evaluate = failing
    with pytest.raises(ApiError) as info:
        await account.csv_days(CARD, NOV)
    assert info.value.code == code
    # Never the raw browser text, which can carry URLs.
    assert "Target page" not in str(info.value)


def test_read_capped(tmp_path):
    small = tmp_path / "small.pdf"
    small.write_bytes(b"%PDF-" + b"x" * 100)
    assert read_capped(small, limit=200) == b"%PDF-" + b"x" * 100
    big = tmp_path / "big.pdf"
    big.write_bytes(b"%PDF-" + b"x" * 1000)
    with pytest.raises(PdfInvalidError) as info:
        read_capped(big, limit=200)
    assert info.value.code == "pdf_too_large"
    assert info.value.details["bytes"] == 1005


class EvalFails:
    def __init__(self, browser: StubBrowser, close_first: bool) -> None:
        self.browser, self.close_first = browser, close_first

    async def evaluate(self, *_a, **_k):
        if self.close_first:
            self.browser.closed = True
        raise PlaywrightError("Execution context was destroyed")


@pytest.mark.parametrize("close_first", [False, True])
async def test_read_tells_navigation_from_a_closed_window(close_first):
    browser = StubBrowser(closed=False)
    browser._page = EvalFails(browser, close_first)
    account = TflAccount(browser)
    if close_first:
        with pytest.raises(ApiError) as info:
            await account._read()
        assert info.value.code == "browser_closed"
    else:
        assert await account._read() is None  # mid-navigation: poll again


class EvalCrashes:
    async def evaluate(self, *_a, **_k):
        raise PlaywrightError("Target crashed")


async def test_read_reports_a_crash_instead_of_polling():
    browser = StubBrowser(closed=False)
    browser._page = EvalCrashes()
    with pytest.raises(ApiError) as info:
        await TflAccount(browser)._read()
    assert info.value.code == "browser_error"


def test_check_session_saved(tmp_path):
    from skill_browser.errors import NotLoggedInError

    from tfl_statement.cli import check_session_saved

    path = tmp_path / "session-cookies.json"
    with pytest.raises(NotLoggedInError) as info:
        check_session_saved(path, 0)
    assert info.value.code == "session_not_saved"
    path.write_text("[{}]")
    check_session_saved(path, path.stat().st_mtime - 1)
    with pytest.raises(NotLoggedInError):
        check_session_saved(path, path.stat().st_mtime + 60)  # stale file
    path.write_text("[]")
    with pytest.raises(NotLoggedInError):
        check_session_saved(path, 0)  # saved, but empty


def test_is_aborted_only_matches_err_aborted():
    from tfl_statement.site import is_aborted

    aborted = ApiError(
        "Could not load /x (net::ERR_ABORTED). Check the network.",
        code="navigation_failed",
    )
    other = ApiError(
        "Could not load /x (net::ERR_NAME_NOT_RESOLVED). Check the network.",
        code="navigation_failed",
    )
    timeout = ApiError("Timed out loading /x", code="navigation_timeout")
    assert is_aborted(aborted)
    assert not is_aborted(other) and not is_aborted(timeout)


async def test_closed_window_still_writes_the_request_log(tmp_path):
    import argparse

    from skill_browser import cli

    from tfl_statement.cli import TOOL

    account = TflAccount(StubBrowser(closed=True))
    assert account.diagnostic_page() is None
    args = argparse.Namespace(home=tmp_path)
    with pytest.raises(ApiError) as info:
        async with cli.diagnose_on_error(
            TOOL, args, account.diagnostic_page, account.network, screenshot=False
        ):
            account.page
    assert info.value.code == "browser_closed"
    log = info.value.details["diagnostics"]["network_log"]
    assert (tmp_path / "diagnostics").exists() and log.endswith(".json")
