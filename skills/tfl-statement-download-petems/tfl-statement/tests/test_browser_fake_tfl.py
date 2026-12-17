"""End to end against a local fake of contactless.tfl.gov.uk, in a real Chromium.

Exercises what unit tests cannot: reading the Billing page's selects and day
rows, the in-page CSV fetch, the PDF button that builds a file in the page and
saves it as a blob download, and the CLI around them. No TfL page is loaded.

The fake serves the contactless site on 127.0.0.1 and the "B2C" sign-in page
on localhost, so the two are different hosts. Set TFL_STATEMENT_TEST_CHROME to
a Chromium binary if patchright's own is not installed; the tests are skipped
when neither is usable.
"""

from __future__ import annotations

import asyncio
from calendar import monthrange
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from skill_browser.browser import open_profile
from skill_browser.errors import (
    ApiError,
    ContractChangedError,
    NotFoundError,
    NotLoggedInError,
    PdfInvalidError,
)

from tfl_statement import cli as cli_mod
from tfl_statement import contract
from tfl_statement import site as site_mod
from tfl_statement.login import interactive_login
from tfl_statement.site import Site, TflAccount

pytestmark = pytest.mark.browser

CARD1 = "aaaabbbbccccddddeeeeffff00001111"
CARD2 = "0123456789abcdef0123456789abcdef"
CARDS = {CARD1: "4321", CARD2: "1111"}
PERIODS = [
    ("7", "Last 7 days only"),
    ("12|2026", "This month"),
    ("11|2026", "November 2026"),
    ("10|2026", "October 2026"),
]
# (card, period) → [(date, pence)], newest first, as the page lists them.
CHARGES = {
    (CARD1, "11|2026"): [
        ("27/11/2026", 220),
        ("13/11/2026", 1550),
        ("09/11/2026", 1550),
    ],
    (CARD1, "12|2026"): [("02/12/2026", 300)],
    (CARD2, "11|2026"): [("20/11/2026", 280)],
}
MONTH_NAMES = {"11": "November", "12": "December", "10": "October"}


def money(pence: int) -> str:
    return f"£{pence // 100}.{pence % 100:02d}"


def billing_html(card: str, period: str, state: FakeTfl) -> str:
    rows = CHARGES.get((card, period), [])
    card_opts = "".join(
        f'<option value="{cid}"{" selected" if cid == card else ""}>ending in {last4}</option>'
        for cid, last4 in CARDS.items()
    )
    period_opts = "".join(
        f'<option value="{v}"{" selected" if v == period else ""}>{t}</option>'
        for v, t in PERIODS
    )
    days = "".join(
        f"""<div class="statements-list"><button class="journey-date-heading">
        <span class="date-link">{d}</span>
        <span class="pull-right travelstatement-billingdetail-priceheading">{money(p)}</span>
        </button><a class="journey-tile"><span class="journey-from">Bank</span>
        <span class="journey-fare">{money(p)}</span></a></div>"""
        for d, p in rows
    )
    month, year = period.split("|")
    label = f"Visa - {CARDS[card]}"
    name = f"{label} - {MONTH_NAMES[month]} {year} (Payments)"
    if not rows:
        statement = (
            "<p>No payment history exists for this card within the selected period.</p>"
        )
    else:
        lines = [
            "Payment Statement",
            "Card:",
            label,
            "Date range:",
            f"01/{int(month):02d}/{year} to "
            f"{monthrange(int(year), int(month))[1]:02d}/{int(month):02d}/{year}",
        ]
        for d, p in rows:
            if state.pdf_drops_day and d == rows[-1][0]:
                continue
            lines += [d, money(p), "Bank to Stratford \\(DLR\\)", money(p)]
        statement = f"""{days}
        <h2>Download statement</h2>
        <p>{name}</p>
        <a href="#" id="travelstatement-pdf-button">Download PDF format</a>
        <a href="/NewStatements/DownloadBillingCsv?Period={period.replace("|", "%7C")}&amp;CardDisplayId={card}">Download CSV format</a>
        <script>
        // Like TfL, the click handler may bind after the page has loaded.
        setTimeout(() => document.getElementById('travelstatement-pdf-button').addEventListener('click', e => {{
          e.preventDefault();
          if ({json.dumps(state.no_download)}) return;
          const lines = {json.dumps(lines)};
          let pdf = '%PDF-1.3\\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\\n' +
            '2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\\n' +
            '3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\\n';
          let text = '';
          for (const s of lines) text += 'BT /F1 10 Tf (' + s + ') Tj ET\\n';
          pdf += '4 0 obj << /Length ' + text.length + ' >>\\nstream\\n' + text + 'endstream\\nendobj\\n';
          pdf += '% ' + 'x'.repeat(6000) + '\\n%%EOF';
          const bytes = Uint8Array.from(pdf, c => c.charCodeAt(0));
          const a = document.createElement('a');
          a.href = URL.createObjectURL(new Blob([bytes], {{type: 'application/pdf'}}));
          a.download = {json.dumps(name + ".pdf")};
          document.body.appendChild(a); a.click();
        }}), {state.handler_delay_ms});
        </script>"""
    sign_out = (
        ""
        if state.drop_sign_out_form
        else '<form action="/HomePage/SignOut" method="post"><button>Sign out</button></form>'
    )
    return f"""<!doctype html><html><body>
    {sign_out}
    <div id="CybotCookiebotDialog" style="position:fixed;inset:0;z-index:9999;background:#fff8">
      Your cookie settings</div>
    <h2>Journey &amp; payment history</h2>
    <form method="get">
      <select id="Period" name="Period">{period_opts}</select>
      <select id="CardDisplayId" name="CardDisplayId">{card_opts}</select>
    </form>
    <h2>Statement</h2>
    {statement}
    </body></html>"""


class FakeTfl:
    def __init__(self) -> None:
        self.port = 0
        self.csv_extra_day = False
        self.pdf_drops_day = False
        self.no_download = False
        self.handler_delay_ms = 0
        self.drop_sign_out_form = False
        self.abort_billing = 0  # answer this many Billing loads with a 204
        self.billing_loads = 0

    @property
    def site(self) -> Site:
        return Site(base_url=f"http://127.0.0.1:{self.port}", auth_host="localhost")


def make_handler(state: FakeTfl):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def signed_in(self) -> bool:
            return self.headers.get("Host", "").startswith("127.0.0.1") and (
                "session=ok" in (self.headers.get("Cookie") or "")
            )

        def send(
            self, status, body=b"", ctype="text/html; charset=utf-8", headers=None
        ):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/authorize":
                return self.send(200, b"<form><input type=password></form>")
            if not self.signed_in():
                return self.send(
                    302,
                    headers={"Location": f"http://localhost:{state.port}/authorize"},
                )
            if url.path == "/Dashboard":
                return self.send(
                    200,
                    b'<form action="/HomePage/SignOut" method="post"></form>Welcome back',
                )
            if url.path == "/NewStatements/Billing":
                state.billing_loads += 1
                if state.abort_billing:
                    # Chromium reports a 204 to a navigation as net::ERR_ABORTED.
                    state.abort_billing -= 1
                    return self.send(204)
                card = query.get("CardDisplayId", CARD1)
                period = query.get("Period", "7")
                if period == "7":
                    period = "12|2026"  # rendered as "last 7 days" here
                return self.send(200, billing_html(card, period, state).encode())
            if url.path == "/NewStatements/DownloadBillingCsv":
                rows = sorted(
                    CHARGES.get((query["CardDisplayId"], query["Period"]), []),
                    key=lambda r: r[0],
                )
                if state.csv_extra_day:
                    rows = [*rows, ("28/11/2026", 99)]
                body = "Date,Daily Charge (GBP)\r\n" + "".join(
                    f"{d},-{p // 100}.{p % 100:02d}\r\n" for d, p in rows
                )
                return self.send(200, body.encode(), "text/csv")
            return self.send(404)

    return Handler


@pytest.fixture
def fake():
    state = FakeTfl()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    state.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state
    server.shutdown()


def _chrome() -> str | None:
    path = os.environ.get("TFL_STATEMENT_TEST_CHROME")
    return path if path and Path(path).exists() else None


def _cookie(state: FakeTfl) -> dict:
    return {
        "name": "session",
        "value": "ok",
        "url": state.site.base_url,
        "expires": time.time() + 3600,
    }


async def _open(tmp_path, state, *, signed_in=True):
    cm = open_profile(
        tmp_path / "profile",
        tool="tfl-statement",
        headless=True,
        executable_path=_chrome(),
        require_existing=False,
    )
    browser = await cm.__aenter__()
    if signed_in:
        await browser.context.add_cookies([_cookie(state)])
    return cm, browser


@pytest.fixture
async def launched(tmp_path, fake):
    try:
        cm, browser = await _open(tmp_path, fake)
    except Exception as exc:  # no usable Chromium here
        pytest.skip(f"Chromium unavailable: {exc}")
    yield fake, browser
    await cm.__aexit__(None, None, None)


async def _statement(account, last4="4321", month="November", year=2026):
    billing = await account.open_billing()
    card = contract.select_card(billing.cards, last4)
    period = contract.select_period(billing.periods, month=month, year=year)
    return await account.statement(card, period)


async def test_billing_lists_cards_and_periods(launched):
    state, browser = launched
    account = TflAccount(browser, state.site)
    billing = await account.open_billing()
    assert [c.last4 for c in billing.cards] == ["4321", "1111"]
    assert [p.value for p in billing.periods] == ["12|2026", "11|2026", "10|2026"]
    assert await account.is_signed_in()


async def test_statement_cross_checks_and_downloads(launched):
    state, browser = launched
    account = TflAccount(browser, state.site)
    statement = await _statement(account)
    assert statement.name.card == "Visa - 4321"
    assert contract.total_pence(statement.days) == 3320
    data = await account.download_pdf(statement)
    assert data.startswith(b"%PDF-")
    contract.check_pdf(data, statement.name, statement.period, statement.days)


async def test_empty_month_is_not_found(launched):
    state, browser = launched
    account = TflAccount(browser, state.site)
    with pytest.raises(NotFoundError) as info:
        await _statement(account, month="October")
    assert info.value.code == "no_payments"


async def test_csv_disagreement_refuses(launched):
    state, browser = launched
    state.csv_extra_day = True
    account = TflAccount(browser, state.site)
    with pytest.raises(ContractChangedError) as info:
        await _statement(account)
    assert info.value.code == "statement_mismatch"
    assert info.value.details["onlyInCsv"] == ["28/11/2026 99"]


async def test_pdf_missing_a_day_is_refused(launched):
    state, browser = launched
    state.pdf_drops_day = True
    account = TflAccount(browser, state.site)
    statement = await _statement(account)
    data = await account.download_pdf(statement)
    with pytest.raises(PdfInvalidError) as info:
        contract.check_pdf(data, statement.name, statement.period, statement.days)
    assert info.value.details["failed"] == ["hasEveryDay"]


async def test_no_download_event(launched, monkeypatch):
    state, browser = launched
    state.no_download = True
    monkeypatch.setattr(site_mod, "DOWNLOAD_ATTEMPTS_MS", (700, 700))
    account = TflAccount(browser, state.site)
    statement = await _statement(account)
    with pytest.raises(PdfInvalidError) as info:
        await account.download_pdf(statement)
    assert info.value.code == "no_download"


async def test_signed_out_fails_fast_with_login_hint(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(site_mod, "SSO_BOUNCE_SECONDS", 1.0)
    try:
        cm, browser = await _open(tmp_path, fake, signed_in=False)
    except Exception as exc:
        pytest.skip(f"Chromium unavailable: {exc}")
    try:
        started = time.monotonic()
        account = TflAccount(browser, fake.site)
        with pytest.raises(NotLoggedInError) as info:
            await account.open_billing()
        assert info.value.code == "redirected_to_sign_in"
        assert "tfl-statement login" in str(info.value)
        assert time.monotonic() - started < 10
        assert await account.is_signed_in() is False
    finally:
        await cm.__aexit__(None, None, None)


def test_cli_end_to_end(tmp_path, fake, monkeypatch, capsys):
    """The real CLI: list, ambiguity, latest, this month, refusal to overwrite."""
    home = tmp_path / "home"

    async def seed_profile():
        cm = open_profile(
            home / "profile",
            tool="tfl-statement",
            headless=True,
            executable_path=_chrome(),
            require_existing=False,
        )
        browser = await cm.__aenter__()
        await browser.context.add_cookies([_cookie(fake)])
        await cm.__aexit__(None, None, None)

    try:
        asyncio.run(seed_profile())
    except Exception as exc:
        pytest.skip(f"Chromium unavailable: {exc}")
    monkeypatch.setattr(cli_mod, "make_site", lambda: fake.site)
    out = tmp_path / "out"
    base = ["--home", str(home), "--headless"]
    if _chrome():
        base += ["--chrome-path", _chrome()]

    assert cli_mod.main([*base, "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [c["last4"] for c in listed["cards"]] == ["4321", "1111"]

    assert cli_mod.main([*base, "download", "--out", str(out)]) == 6
    err = json.loads(capsys.readouterr().err)
    assert err["error"] == "ambiguous_card" and len(err["details"]["options"]) == 2

    args = [*base, "download", "--latest", "--card", "4321", "--out", str(out)]
    assert cli_mod.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    path = Path(result["path"])
    assert path.name == "TfL_Statement_November_2026_4321_GBP33.20.pdf"
    assert path.read_bytes().startswith(b"%PDF-")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert result["total"] == "33.20" and result["warnings"] == []
    assert len(result["days"]) == 3

    assert cli_mod.main(args) == 10
    assert json.loads(capsys.readouterr().err)["error"] == "output_exists"

    this_month = [
        *base,
        "download",
        "--month",
        "dec",
        "--card",
        "4321",
        "--out",
        str(out),
    ]
    assert cli_mod.main(this_month) == 0
    result = json.loads(capsys.readouterr().out)
    assert "partial" in result["warnings"][0]

    missing = [*base, "download", "--month", "mar", "--year", "2024", "--card", "1111"]
    assert cli_mod.main(missing) == 6
    assert json.loads(capsys.readouterr().err)["error"] == "statement_not_found"

    # A PDF that fails its checks is never written.
    fake.pdf_drops_day = True
    bad_out = tmp_path / "bad"
    bad = [*base, "download", "--month", "nov", "--card", "4321", "--out", str(bad_out)]
    assert cli_mod.main(bad) == 7
    err = json.loads(capsys.readouterr().err)
    assert err["error"] == "pdf_mismatch" and err["details"]["failed"] == [
        "hasEveryDay"
    ]
    assert not bad_out.exists() or not any(bad_out.iterdir())


async def test_late_bound_pdf_handler_is_retried(launched, monkeypatch):
    state, browser = launched
    # The first click lands before the handler binds (as seen live) and is
    # lost; the retry after the first attempt times out succeeds.
    state.handler_delay_ms = 1_000
    monkeypatch.setattr(site_mod, "DOWNLOAD_ATTEMPTS_MS", (2_500, 5_000))
    account = TflAccount(browser, state.site)
    statement = await _statement(account)
    data = await account.download_pdf(statement)
    contract.check_pdf(data, statement.name, statement.period, statement.days)


async def test_missing_sign_out_form_is_a_site_change_not_a_login(launched):
    """TfL moving its sign-out form must not send the user round a login loop."""
    state, browser = launched
    state.drop_sign_out_form = True
    account = TflAccount(browser, state.site)
    started = time.monotonic()
    with pytest.raises(ContractChangedError) as info:
        await account.open_billing()
    assert info.value.code == "signed_in_marker_missing"
    assert time.monotonic() - started < 10  # at once, not after the page timeout
    # The card list still counts as a session, so a login poll succeeds.
    assert await account.is_signed_in() is True


async def test_login_with_missing_sign_out_form_reports_the_change(launched):
    state, browser = launched
    state.drop_sign_out_form = True
    account = TflAccount(browser, state.site)
    started = time.monotonic()
    with pytest.raises(ContractChangedError) as info:
        await interactive_login(browser, account, timeout_seconds=30)
    assert info.value.code == "signed_in_marker_missing"
    assert time.monotonic() - started < 15  # accepted, not waited out


def test_cli_missing_sign_out_form_exits_5_with_diagnostics(
    tmp_path, fake, monkeypatch, capsys
):
    home = tmp_path / "home"

    async def seed_profile():
        cm = open_profile(
            home / "profile",
            tool="tfl-statement",
            headless=True,
            executable_path=_chrome(),
            require_existing=False,
        )
        browser = await cm.__aenter__()
        await browser.context.add_cookies([_cookie(fake)])
        await cm.__aexit__(None, None, None)

    try:
        asyncio.run(seed_profile())
    except Exception as exc:
        pytest.skip(f"Chromium unavailable: {exc}")
    monkeypatch.setattr(cli_mod, "make_site", lambda: fake.site)
    fake.drop_sign_out_form = True
    base = ["--home", str(home), "--headless"]
    if _chrome():
        base += ["--chrome-path", _chrome()]
    assert cli_mod.main([*base, "list"]) == 5
    err = json.loads(capsys.readouterr().err)
    assert err["error"] == "signed_in_marker_missing"
    assert Path(err["details"]["diagnostics"]["network_log"]).exists()


async def test_aborted_navigation_is_retried_once(launched, monkeypatch):
    state, browser = launched
    monkeypatch.setattr(site_mod, "ABORT_RETRY_SECONDS", 0.1)
    state.abort_billing = 1
    account = TflAccount(browser, state.site)
    billing = await account.open_billing()
    assert [c.last4 for c in billing.cards] == ["4321", "1111"]
    assert state.billing_loads == 2


async def test_second_abort_is_reported(launched, monkeypatch):
    state, browser = launched
    monkeypatch.setattr(site_mod, "ABORT_RETRY_SECONDS", 0.1)
    state.abort_billing = 2
    account = TflAccount(browser, state.site)
    with pytest.raises(ApiError) as info:
        await account.open_billing()
    assert info.value.code == "navigation_failed"
    assert "ERR_ABORTED" in str(info.value)
    assert state.billing_loads == 2  # one retry, no more
