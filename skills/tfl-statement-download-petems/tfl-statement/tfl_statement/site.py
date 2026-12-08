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

from tfl_statement import contract
from tfl_statement.contract import Card, Day, DownloadName, Period

logger = logging.getLogger(__name__)

NAV_TIMEOUT_MS = 30_000
PAGE_TIMEOUT_SECONDS = 25.0
SSO_BOUNCE_SECONDS = 10.0
CSV_TIMEOUT_MS = 20_000
DOWNLOAD_TIMEOUT_MS = 30_000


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
    days: list[Day]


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

    def start_recording(self) -> None:
        if not self._listening:
            self.browser.context.on("response", self.network.on_response)
            self._listening = True

    async def goto(self, page: Any, url: str) -> None:
        await nav.goto(
            page,
            url,
            tool=contract.TOOL_NAME,
            barrier=self.site.barrier,
            timeout_ms=NAV_TIMEOUT_MS,
        )

    async def _read(self) -> dict[str, Any] | None:
        try:
            raw = await self.page.evaluate(
                _READ_BILLING,
                {
                    "signOut": contract.SIGN_OUT_ACTION,
                    "noHistory": contract.NO_HISTORY_MARKER,
                },
            )
        except Exception:
            return None  # mid-navigation
        return raw if isinstance(raw, dict) else None

    # -- session ---------------------------------------------------------

    async def is_signed_in(self) -> bool:
        """One login poll: any page on the contactless site with a sign-out form."""
        if not self.site.is_site_url(self.page.url):
            return False
        raw = await self._read()
        return bool(raw and raw.get("signedIn"))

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
                if raw and raw.get("signedIn") and raw.get("cards") is not None:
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
        contract.check_days(days, await self.csv_days(card, period))
        return Statement(card=card, period=period, name=name, days=days)

    async def csv_days(self, card: Card, period: Period) -> list[Day]:
        result = await self.page.evaluate(
            _FETCH_CSV,
            {
                "path": contract.csv_path(card.id, period.value),
                "timeoutMs": CSV_TIMEOUT_MS,
            },
        )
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
        from patchright.async_api import TimeoutError as PlaywrightTimeoutError

        button = self.page.locator("#travelstatement-pdf-button")
        try:
            async with self.page.expect_download(timeout=DOWNLOAD_TIMEOUT_MS) as info:
                await button.click()
            download = await info.value
        except PlaywrightTimeoutError:
            raise PdfInvalidError(
                "Clicking 'Download PDF format' produced no download",
                code="no_download",
            ) from None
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
            return Path(await download.path()).read_bytes()
        finally:
            try:
                await download.delete()
            except Exception:
                logger.debug(
                    "Deleting the browser's download copy failed", exc_info=True
                )
