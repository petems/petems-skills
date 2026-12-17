"""``tfl-statement``: list and download TfL contactless payment statements as PDFs.

The command shape, JSON output and exit codes come from skill_browser.cli.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time

from skill_browser import cli
from skill_browser.errors import NotLoggedInError
from skill_browser.files import write_private_atomic
from skill_browser.months import parse_month
from skill_browser.pdf import validate_pdf

from tfl_statement import contract
from tfl_statement.site import Site, TflAccount

TOOL = cli.Tool(
    name=contract.TOOL_NAME,
    description="List and download TfL contactless payment statements from a dedicated browser profile.",
    env_prefix="TFL_STATEMENT",
    # The contactless site's sign-in cookies have no expiry, so Chromium drops
    # them on exit and every run would need a fresh login. Carry them across
    # runs in ~/.tfl-statement/session-cookies.json (0600).
    keep_session_cookies=True,
)

# A month with 7 charged days printed to 20.6 KB; the TfL logo and header alone are
# several KB, so anything under this is not a real statement.
PDF_MIN_BYTES = 4_000


def make_site() -> Site:
    """Overridden in tests to point at a local fake."""
    return Site()


async def cmd_list(args: argparse.Namespace) -> None:
    async with cli.session(TOOL, args) as browser:
        account = TflAccount(browser, make_site())
        account.start_recording()
        async with cli.diagnose_on_error(
            TOOL, args, account.diagnostic_page, account.network, screenshot=False
        ):
            billing = await account.open_billing()
            cli.emit(
                {
                    "cards": [c.as_dict() for c in billing.cards],
                    "periods": [p.as_dict() for p in billing.periods],
                }
            )


async def cmd_download(args: argparse.Namespace) -> None:
    month = parse_month(args.month) if args.month else None
    out_dir = Path(args.out).expanduser()
    async with cli.session(TOOL, args) as browser:
        account = TflAccount(browser, make_site())
        account.start_recording()
        async with cli.diagnose_on_error(
            TOOL,
            args,
            account.diagnostic_page,
            account.network,
            # The statement page shows the card holder's name and address.
            screenshot=False,
        ):
            billing = await account.open_billing()
            card = contract.select_card(billing.cards, args.card)
            period = contract.select_period(
                billing.periods, month=month, year=args.year
            )
            statement = await account.statement(card, period)
            data = await account.download_pdf(statement)
            validate_pdf(
                200, "", data, min_bytes=PDF_MIN_BYTES, check_content_type=False
            )
            contract.check_pdf(data, statement.name, period, statement.days)
            # Totals come from TfL's CSV, which parse_csv limits to charges.
            total = contract.total_pence(statement.charges)
            path = out_dir / contract.statement_filename(card, period, total)
            write_private_atomic(path, data, overwrite=args.overwrite)
            # Emitted inside the profile block, so a result is never lost to an
            # unconfirmed close that raises on the way out.
            cli.emit(
                {
                    "path": str(path),
                    "bytes": len(data),
                    "month": period.month,
                    "year": period.year,
                    "card": statement.name.card,
                    "total": contract.format_pence(total),
                    "currency": contract.CURRENCY,
                    "days": [
                        {"date": d.date, "amount": contract.format_pence(d.pence)}
                        # Newest first, as the Billing page lists them.
                        for d in sorted(
                            statement.charges, key=contract.date_key, reverse=True
                        )
                    ],
                    "warnings": contract.sanity_warnings(period, statement.charges),
                }
            )


def check_session_saved(path: Path, since: float) -> None:
    """The session cookies were written by this login's browser close.

    TfL's sign-in cookies have no expiry, so they only survive a restart in
    this file. ``BrowserManager`` logs a failed save rather than raising, so
    a login that could not save it would look successful and the next run
    would be signed out.
    """
    try:
        stat = path.stat()
    except OSError:
        stat = None
    if stat is None or stat.st_mtime < since or stat.st_size < 3:
        raise NotLoggedInError(
            "Signed in, but the session could not be saved for the next run. "
            f"Run `{TOOL.name} login` again; if it repeats, run it with -v.",
            code="session_not_saved",
        )


async def cmd_login(args: argparse.Namespace) -> None:
    from tfl_statement.login import interactive_login

    started = time.time()
    async with cli.session(
        TOOL, args, require_existing=False, headless=False
    ) as browser:
        account = TflAccount(browser, make_site())
        account.start_recording()
        async with cli.diagnose_on_error(
            TOOL, args, account.diagnostic_page, account.network, screenshot=False
        ):
            result = await interactive_login(
                browser, account, timeout_seconds=args.timeout
            )
        cookie_file = browser.session_cookie_path
    # The cookies are saved as the browser closes, so check after the block.
    check_session_saved(cookie_file, started)
    cli.emit({**result, "profile": str(args.profile)})


def build_parser() -> argparse.ArgumentParser:
    parser, sub = cli.build_parser(TOOL)
    sub.add_parser("list", help="print contactless cards and statement months as JSON")
    download = sub.add_parser(
        "download", help="download one month's statement as a PDF"
    )
    which = download.add_mutually_exclusive_group()
    which.add_argument(
        "--latest",
        action="store_true",
        help="the most recent complete month (default)",
    )
    which.add_argument("--month", help="statement month: November, nov or 11")
    download.add_argument("--year", type=int, help="statement year, e.g. 2026")
    download.add_argument(
        "--card",
        help="the card's last four digits (needed when the account has several cards)",
    )
    cli.add_output_args(download)
    return parser


def validate(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.command != "download":
        return
    if args.year and args.latest:
        parser.error("--year only combines with --month (or on its own)")
    if args.month:
        try:
            parse_month(args.month)
        except ValueError as exc:
            parser.error(str(exc))
    if args.card and not contract.is_last4(args.card):
        parser.error("--card must be the card's last four digits")


def main(argv: list[str] | None = None) -> int:
    return cli.run(
        TOOL,
        build_parser(),
        {"login": cmd_login, "list": cmd_list, "download": cmd_download},
        argv,
        validate=validate,
    )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
