"""Driving contactless.tfl.gov.uk: session, Billing page, CSV and the PDF download.

The browser is a transport. Every decision about what comes back is made in
Python by :mod:`tfl_statement.contract`.

TfL has no server-side PDF. The Billing page embeds the statement (and the
holder's name and address) in a jsPDF builder, and the "Download PDF format"
button generates the file in the page and saves it as a blob download. The
CLI clicks that button and takes the browser download, so the PDF is exactly
the one a person would get.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Any

from skill_browser import nav
from skill_browser.diagnostics import NetworkLog
from skill_browser.errors import (
    ApiError,
    ContractChangedError,
    NotFoundError,
    NotLoggedInError,
    PdfInvalidError,
)
from skill_browser.pdf import DEFAULT_MAX_BYTES

from tfl_statement import contract
from tfl_statement.contract import Card, Day, DownloadName, Period

logger = logging.getLogger(__name__)

NAV_TIMEOUT_MS = 30_000
PAGE_TIMEOUT_SECONDS = 25.0
SSO_BOUNCE_SECONDS = 10.0
CSV_TIMEOUT_MS = 20_000
LOAD_WAIT_MS = 15_000
ABORT_RETRY_SECONDS = 1.0
# A first click can land before the handler is bound, so one retry.
DOWNLOAD_ATTEMPTS_MS = (10_000, 20_000)


@dataclass(frozen=True)
class Site:
    """Where TfL lives. Overridable only so tests can serve a local fake."""

    base_url: str = contract.BASE_URL
    auth_host: str = contract.AUTH_HOST

    @property
    def host(self) -> str:
        return contract.host_of(self.base_url)

    def barrier(self, url: str) -> str | None:
        """Why *url* is a sign-in page, else None."""
        if contract.host_of(url) == self.auth_host:
            return f"sign-in page at {self.auth_host}"
        return None

    def is_site_url(self, url: str) -> bool:
        return contract.host_of(url) == self.host


# Reads the Billing page. Returns card and period options, the day headings
# and the download name; never the holder's name, address or journey details.
_READ_BILLING = """
({signOut, noHistory}) => {
  const card = document.querySelector('#CardDisplayId');
  const period = document.querySelector('#Period');
  const opts = s => s ? [...s.options].map(o => ({value: o.value, text: o.text, selected: o.selected})) : null;
  const text = sel => { const e = document.querySelector(sel); return e ? e.textContent.trim() : null; };
  let name = null;
  for (const h of document.querySelectorAll('h2')) {
    if (h.textContent.trim() === 'Download statement') {
      let p = h.nextElementSibling;
      while (p && p.tagName !== 'P') p = p.nextElementSibling;
      if (p) name = p.textContent.trim();
    }
  }
  return {
    signedIn: !!document.querySelector(`form[action="${signOut}"]`),
    cards: opts(card),
    periods: opts(period),
    noHistory: (document.body && document.body.innerText || '').includes(noHistory),
    days: [...document.querySelectorAll('.statements-list')].map(row => ({
      date: (row.querySelector('.journey-date-heading .date-link') || {}).textContent?.trim() ?? null,
      amount: (row.querySelector('.journey-date-heading .travelstatement-billingdetail-priceheading') || {}).textContent?.trim() ?? null,
    })),
    downloadName: name,
    hasPdfButton: !!document.querySelector('#travelstatement-pdf-button'),
  };
}
"""

_FETCH_CSV = """
async ({path, timeoutMs}) => {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(path, {credentials: 'same-origin', redirect: 'manual', signal: ctl.signal});
    return {status: r.status, type: r.headers.get('content-type') || '', text: r.status === 200 ? await r.text() : null};
  } catch (e) {
    return {networkError: e && e.name === 'AbortError' ? 'timeout' : 'fetch_failed'};
  } finally { clearTimeout(timer); }
}
"""


@dataclass(frozen=True)
class Billing:
    """One loaded Billing page, already checked against the contract."""

    cards: list[Card]
    periods: list[Period]
    selected_card: str | None
    selected_period: str | None
    raw: dict[str, Any]


@dataclass(frozen=True)
class Statement:
    card: Card
    period: Period
    name: DownloadName
    days: list[Day]  # as the page (and so the PDF) shows them: unsigned
    charges: list[Day]  # TfL's CSV; parse_csv refuses anything but charges


class TflAccount:
    """One signed-in TfL contactless account, driven from Python."""

    def __init__(self, browser: Any, site: Site | None = None) -> None:
        self.browser = browser
        self.site = site or Site()
        self.network = NetworkLog(match=self.site.is_site_url)
        self._listening = False

    @property
    def page(self) -> Any:
        return self.browser.page

    def diagnostic_page(self) -> Any:
        """The page, or ``None`` once the window is gone.

        ``self.page`` raises ``browser_closed`` when the user closes the
        window; diagnostics must still write the request log then, and
        ``capture`` records a ``None`` page path when it cannot read one.
        """
        try:
            return self.browser.page
        except ApiError:
            return None

    def start_recording(self) -> None:
        if not self._listening:
            self.browser.context.on("response", self.network.on_response)
            self._listening = True

    async def goto(self, page: Any, url: str) -> None:
        """Navigate, retrying once if the load is aborted.

        The first Billing load after a fresh login failed once with
        ``net::ERR_ABORTED`` (live, 2026-12-08): something else navigated
        the page mid-load, and the same command then succeeded on every
        retry. Only that error is retried; any other failure, or a second
        abort, is raised as before.
        """
        for attempt in range(2):
            try:
                await nav.goto(
                    page,
                    url,
                    tool=contract.TOOL_NAME,
                    barrier=self.site.barrier,
                    timeout_ms=NAV_TIMEOUT_MS,
                )
                return
            except ApiError as exc:
                if attempt or not is_aborted(exc):
                    raise
                logger.info("Navigation was aborted; retrying once")
                await asyncio.sleep(ABORT_RETRY_SECONDS)

    async def _read(self) -> dict[str, Any] | None:
        """The Billing page's facts, or None while the page is mid-navigation.

        A closed window raises ``browser_closed`` (from ``self.page``, or from
        :meth:`_browser_failure` if it closes mid-evaluate), so it is never
        mistaken for a signed-out session.
        """
        from patchright.async_api import Error as PlaywrightError

        page = self.page
        try:
            raw = await page.evaluate(
                _READ_BILLING,
                {
                    "signOut": contract.SIGN_OUT_ACTION,
                    "noHistory": contract.NO_HISTORY_MARKER,
                },
            )
        except PlaywrightError as exc:
            failure = self._browser_failure("reading the Billing page", exc)
            if failure.code == "browser_closed" or not is_navigation_churn(exc):
                # A crash or protocol fault is not a signed-out page: report
                # it (with diagnostics) instead of polling into not_signed_in.
                raise failure from None
            return None  # the execution context went away mid-navigation
        return raw if isinstance(raw, dict) else None

    # -- session ---------------------------------------------------------

    async def is_signed_in(self) -> bool:
        """One login poll: a contactless page with a sign-out form or a card list.

        Signed out, the Billing page redirects to B2C, so its card select is
        proof of a session too. Accepting it here means a change to the
        sign-out form cannot trap the human in an endless login; the
        :meth:`open_billing` that follows login reports the change instead.
        """
        if not self.site.is_site_url(self.page.url):
            return False
        raw = await self._read()
        return bool(raw and (raw.get("signedIn") or raw.get("cards") is not None))

    # -- Billing page ----------------------------------------------------

    async def open_billing(
        self, card_id: str | None = None, period: str | None = None
    ) -> Billing:
        """Load the Billing page (for a card and month), confirm the session."""
        page = self.page
        await self.goto(
            page, self.site.base_url + contract.billing_path(card_id, period)
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + PAGE_TIMEOUT_SECONDS
        raw: dict[str, Any] | None = None
        while loop.time() < deadline:
            # B2C may bounce through account.tfl.gov.uk and straight back.
            reason = await nav.wait_off_barrier(
                page, self.site.barrier, timeout=SSO_BOUNCE_SECONDS
            )
            if reason:
                raise NotLoggedInError(
                    f"Not signed in ({reason}). Run `{contract.TOOL_NAME} login`.",
                    code="redirected_to_sign_in",
                )
            if self.site.is_site_url(page.url):
                raw = await self._read()
                if raw and raw.get("cards") is not None:
                    break
            await asyncio.sleep(0.5)
        else:
            if raw and raw.get("signedIn"):
                raise ContractChangedError(
                    "The Billing page loaded signed in but has no card select.",
                    code="billing_page_unrecognised",
                )
            raise NotLoggedInError(
                f"The Billing page never loaded signed in. Run `{contract.TOOL_NAME} login`.",
                code="not_signed_in",
                host=contract.host_of(page.url),
            )

        if not raw.get("signedIn"):
            # The card list only renders for a session, so the session is
            # fine and the marker moved. Telling the user to log in again
            # would loop forever; this is a site change, with diagnostics.
            raise ContractChangedError(
                "The Billing page shows its card list but not the sign-out form "
                f"({contract.SIGN_OUT_ACTION}) the CLI uses to recognise a session.",
                code="signed_in_marker_missing",
            )

        def selected(options: Any) -> str | None:
            for option in options if isinstance(options, list) else []:
                if isinstance(option, dict) and option.get("selected"):
                    return option.get("value")
            return None

        return Billing(
            cards=contract.parse_cards(raw.get("cards")),
            periods=contract.parse_periods(raw.get("periods")),
            selected_card=selected(raw.get("cards")),
            selected_period=selected(raw.get("periods")),
            raw=raw,
        )

    async def statement(self, card: Card, period: Period) -> Statement:
        """Open one card's month, cross-check it against TfL's CSV."""
        billing = await self.open_billing(card.id, period.value)
        if billing.selected_card != card.id or billing.selected_period != period.value:
            raise ContractChangedError(
                "The Billing page did not open the requested card and month",
                code="wrong_statement",
            )
        raw = billing.raw
        if raw.get("noHistory") and not raw.get("days"):
            raise NotFoundError(
                f"No contactless charges on card {card.last4} in "
                f"{period.month} {period.year}.",
                code="no_payments",
                card=card.as_dict(),
                period=period.as_dict(),
                available=[p.as_dict() for p in billing.periods],
            )
        days = contract.parse_page_days(raw.get("days"), period)
        if not days:
            raise ContractChangedError(
                "The Billing page shows neither charges nor 'no payment history'",
                code="days_shape_changed",
            )
        name = contract.parse_download_name(raw.get("downloadName"), card, period)
        if not raw.get("hasPdfButton"):
            raise ContractChangedError(
                "The Billing page has no 'Download PDF format' button",
                code="pdf_button_missing",
            )
        charges = await self.csv_days(card, period)
        contract.check_days(days, charges)
        return Statement(
            card=card, period=period, name=name, days=days, charges=charges
        )

    def _browser_failure(self, what: str, exc: Exception) -> ApiError:
        """A Patchright failure as a typed error, naming no URL or browser text."""
        try:
            self.browser.page  # raises browser_closed if the window is gone
        except ApiError as closed:
            return closed
        return ApiError(
            f"The browser failed while {what} ({type(exc).__name__})",
            code="browser_error",
        )

    async def csv_days(self, card: Card, period: Period) -> list[Day]:
        from patchright.async_api import Error as PlaywrightError

        try:
            result = await self.page.evaluate(
                _FETCH_CSV,
                {
                    "path": contract.csv_path(card.id, period.value),
                    "timeoutMs": CSV_TIMEOUT_MS,
                },
            )
        except PlaywrightError as exc:
            raise self._browser_failure("fetching the CSV statement", exc) from None
        if not isinstance(result, dict):
            result = {"networkError": "no_result"}
        if result.get("networkError"):
            raise ApiError(
                "The CSV statement could not be fetched",
                code="network_error",
                detail=result["networkError"],
            )
        status = result.get("status")
        if status in (0, 301, 302, 303, 307, 401, 403):
            # redirect: 'manual' reports a sign-in bounce as status 0.
            raise NotLoggedInError(
                f"The CSV statement redirected to sign-in. Run `{contract.TOOL_NAME} login`.",
                code="csv_unauthorized",
            )
        if status != 200:
            raise ApiError(
                f"The CSV statement returned HTTP {status}",
                code="csv_failed",
                status=status,
            )
        if "csv" not in str(result.get("type")).lower():
            raise ContractChangedError(
                "The CSV statement is not text/csv", code="csv_shape_changed"
            )
        return contract.parse_csv(result.get("text"), period)

    # -- PDF -------------------------------------------------------------

    async def download_pdf(self, statement: Statement) -> bytes:
        """Click "Download PDF format" and take the browser download."""
        from patchright.async_api import Error as PlaywrightError
        from patchright.async_api import TimeoutError as PlaywrightTimeoutError

        page = self.page
        # The button's handler is bound in jQuery's document.ready, behind the
        # page's third-party scripts, so a click before then does nothing. Let
        # the page finish loading first. Best effort: a tracker that never
        # finishes must not block the download.
        try:
            await page.wait_for_load_state("load", timeout=LOAD_WAIT_MS)
        except PlaywrightError:
            logger.debug("The Billing page did not finish loading; clicking anyway")
        button = page.locator("#travelstatement-pdf-button")
        download = None
        for timeout_ms in DOWNLOAD_ATTEMPTS_MS:
            try:
                async with page.expect_download(timeout=timeout_ms) as info:
                    # Dispatched, not clicked: TfL's cookie banner can cover
                    # the button, and a pointer click then waits on it until
                    # it times out. The jQuery handler fires either way, and
                    # no cookie choice is made for the user.
                    await button.dispatch_event("click")
                download = await info.value
                break
            except PlaywrightTimeoutError:
                logger.info("No download after %d ms; clicking again", timeout_ms)
            except PlaywrightError as exc:
                raise self._browser_failure("downloading the PDF", exc) from None
        if download is None:
            raise PdfInvalidError(
                "Clicking 'Download PDF format' produced no download",
                code="no_download",
            )
        try:
            failure = await download.failure()
            if failure:
                raise PdfInvalidError(
                    f"The browser download failed ({failure})", code="download_failed"
                )
            expected = (
                f"{statement.name.card} - {statement.period.month} "
                f"{statement.period.year} (Payments).pdf"
            )
            if download.suggested_filename != expected:
                raise ContractChangedError(
                    "The download is not this statement's PDF", code="wrong_download"
                )
            return read_capped(Path(await download.path()))
        except PlaywrightError as exc:
            raise self._browser_failure("reading the PDF download", exc) from None
        finally:
            try:
                await download.delete()
            except Exception:
                logger.debug(
                    "Deleting the browser's download copy failed", exc_info=True
                )


def read_capped(path: Path, limit: int = DEFAULT_MAX_BYTES) -> bytes:
    """The file's bytes, refusing anything over *limit* without reading it all."""
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise PdfInvalidError(
            f"The PDF is over the {limit}-byte cap",
            code="pdf_too_large",
            bytes=path.stat().st_size,
        )
    return data


# What Patchright says when a navigation replaces the page under evaluate().
_NAVIGATION_CHURN = (
    "Execution context was destroyed",
    "Cannot find context with specified id",
    "because of a navigation",
)


def is_navigation_churn(exc: Exception) -> bool:
    """An evaluate() cut short by a navigation, so polling again is right."""
    return any(marker in str(exc) for marker in _NAVIGATION_CHURN)


def is_aborted(exc: ApiError) -> bool:
    """A navigation that another navigation (or a 204) cut short.

    ``skill_browser.nav.goto`` names the ``net::`` code in its message and
    nowhere else, so this reads it there.
    """
    return exc.code == "navigation_failed" and "net::ERR_ABORTED" in str(exc)
