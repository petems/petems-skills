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
