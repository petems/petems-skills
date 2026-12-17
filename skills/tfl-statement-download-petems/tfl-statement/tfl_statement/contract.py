"""The TfL Contactless and Oyster account contract, as pure functions.

Everything the CLI knows about contactless.tfl.gov.uk lives here: URLs, the
card and period selects on the Billing page, the daily charge rows, the CSV
statement, the download name and the text of the PDF TfL builds in the page.
None of it touches a browser, so all of it is unit-tested.
``references/tfl-contactless-pages.md`` is the source of truth; when that file
changes, this one changes with it.
"""

from __future__ import annotations

from calendar import monthrange
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime
import re
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from skill_browser.errors import (
    ContractChangedError,
    InvalidIdentifierError,
    NotFoundError,
    PdfInvalidError,
)
from skill_browser.months import MONTHS

TOOL_NAME = "tfl-statement"

BASE_URL = "https://contactless.tfl.gov.uk"
AUTH_HOST = "account.tfl.gov.uk"
BILLING_PATH = "/NewStatements/Billing"
CSV_PATH = "/NewStatements/DownloadBillingCsv"
# Every signed-in page has this form; the signed-out home page does not.
SIGN_OUT_ACTION = "/HomePage/SignOut"

NO_HISTORY_MARKER = "No payment history exists"
PDF_TITLE = "Payment Statement"
CSV_HEADER = ("Date", "Daily Charge (GBP)")
CURRENCY = "GBP"
TIMEZONE = ZoneInfo("Europe/London")  # TfL's months are London months
LAST_7_DAYS = "7"  # the Period select's "Last 7 days only" option

_CARD_ID = re.compile(r"^[0-9a-f]{32}$")
_LAST4 = re.compile(r"ending in (\d{4})")
_PERIOD = re.compile(r"^(1[0-2]|[1-9])\|(\d{4})$")
_DATE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")
_AMOUNT = re.compile(r"^(-)?£(\d{1,4})\.(\d{2})$")
_CSV_AMOUNT = re.compile(r"^(-)?(\d{1,4})\.(\d{2})$")
# "Visa - 4321 - November 2026 (Payments)". The scheme name is letters and
# spaces only ("Visa", "American Express"), so the card name never carries
# quotes or shell syntax into anything that echoes it.
_DOWNLOAD_NAME = re.compile(
    r"^(?P<card>[A-Za-z][A-Za-z ]{0,30} - (?P<last4>\d{4})) - "
    r"(?P<month>[A-Z][a-z]+) (?P<year>\d{4}) "
    r"\(Payments\)$"
)


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def path_of(url: str) -> str:
    return urlsplit(url).path or "/"


# -- identifiers -------------------------------------------------------------


def validate_card_id(value: Any) -> str:
    if not isinstance(value, str) or not _CARD_ID.match(value):
        raise InvalidIdentifierError(
            "A card display id is not 32 lowercase hex characters", field="cardId"
        )
    return value


def is_last4(value: str) -> bool:
    return len(value) == 4 and value.isdigit()


def period_value(month: str, year: int) -> str:
    """``("November", 2026)`` → ``11|2026``, the Billing page's ``Period`` value."""
    if month not in MONTHS or not 2000 <= year <= 2100:
        raise InvalidIdentifierError("Not a statement month", field="period")
    return f"{MONTHS.index(month) + 1}|{year}"


def billing_path(card_id: str | None = None, period: str | None = None) -> str:
    """The Billing page, built only from parts that passed their guards."""
    if card_id is None:
        return BILLING_PATH
    path = f"{BILLING_PATH}?CardDisplayId={validate_card_id(card_id)}"
    if period is not None:
        path += f"&Period={quote(_validate_period(period), safe='')}"
    return path


def csv_path(card_id: str, period: str) -> str:
    return (
        f"{CSV_PATH}?Period={quote(_validate_period(period), safe='')}"
        f"&CardDisplayId={validate_card_id(card_id)}"
    )


def _validate_period(value: Any) -> str:
    if not isinstance(value, str) or not _PERIOD.match(value):
        raise InvalidIdentifierError("A period is not like 11|2026", field="period")
    return value


# -- cards and periods -------------------------------------------------------


@dataclass(frozen=True)
class Card:
    # TfL issues a new display id per sign-in session, so it is never shown
    # to the user or accepted on the command line: only the last four digits.
    id: str
    last4: str
    label: str  # "ending in 4321", as the select shows it

    def as_dict(self) -> dict[str, Any]:
        return {"last4": self.last4, "label": self.label}


@dataclass(frozen=True)
class Period:
    value: str  # "11|2026"
    month: str
    year: int
    current: bool  # "This month": not over yet, so the statement is partial

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _options(raw: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise ContractChangedError(
            f"The Billing page has no {field} select", code="billing_page_unrecognised"
        )
    # Every option must have the expected shape: dropping an odd one would
    # leave an incomplete list that could select the wrong card or month.
    if not all(
        isinstance(o, dict)
        and isinstance(o.get("value"), str)
        and isinstance(o.get("text"), str)
        for o in raw
    ):
        raise ContractChangedError(
            f"A {field} option changed shape", code=f"{field}_shape_changed"
        )
    return raw


def parse_cards(raw: Any) -> list[Card]:
    """The ``CardDisplayId`` select's options, as cards."""
    cards = []
    for option in _options(raw, "card"):
        value, text = option.get("value"), option.get("text")
        last4 = _LAST4.search(text)
        if not _CARD_ID.match(value) or not last4:
            raise ContractChangedError(
                "A card option changed shape", code="card_shape_changed"
            )
        cards.append(Card(id=value, last4=last4.group(1), label=" ".join(text.split())))
    return cards


def london_today() -> date:
    return datetime.now(TIMEZONE).date()


def parse_periods(raw: Any, today: date | None = None) -> list[Period]:
    """The ``Period`` select's months, newest first. "Last 7 days" (``7``) is skipped.

    A month is ``current`` (not over, so partial) if TfL labels it "This
    month" *or* it is not yet over in London. The second test means a label
    change, say to "December 2026", can never make the unfinished month
    look complete and get picked by ``--latest``.
    """
    today = today or london_today()
    this_month = (today.year, today.month)
    periods = []
    for option in _options(raw, "period"):
        value, text = option.get("value"), option.get("text")
        if value == LAST_7_DAYS:
            continue
        match = _PERIOD.match(value)
        if not match:
            raise ContractChangedError(
                "A period option's value changed shape",
                code="period_shape_changed",
                value=value[:20],
            )
        month, year = MONTHS[int(match.group(1)) - 1], int(match.group(2))
        text = " ".join(text.split())
        labelled_current = text == "This month"
        if not labelled_current and text != f"{month} {year}":
            raise ContractChangedError(
                "A period option's label does not match its value",
                code="period_shape_changed",
                value=value,
            )
        not_over = (year, int(match.group(1))) >= this_month
        periods.append(
            Period(
                value=value,
                month=month,
                year=year,
                current=labelled_current or not_over,
            )
        )
    if not periods:
        raise ContractChangedError(
            "The Billing page lists no months", code="period_shape_changed"
        )
    periods.sort(key=lambda p: (p.year, MONTHS.index(p.month)), reverse=True)
    return periods


def select_card(cards: list[Card], wanted: str | None) -> Card:
    """One card: the only one, or the one whose last four digits match."""
    if not cards:
        raise NotFoundError(
            "No contactless card on this account", code="no_cards", available=[]
        )
    options = [c.as_dict() for c in cards]
    if wanted is None:
        if len(cards) == 1:
            return cards[0]
        raise NotFoundError(
            f"{len(cards)} contactless cards on this account. Pick one with --card.",
            code="ambiguous_card",
            options=options,
        )
    matches = [c for c in cards if c.last4 == wanted]
    if len(matches) == 1:
        return matches[0]
    if matches:
        # Display ids change per session, so there is nothing stable to pick by.
        raise NotFoundError(
            "More than one card on this account ends in those digits. Hide the "
            "other one on the TfL site, or download it there.",
            code="duplicate_last4",
            options=[c.as_dict() for c in matches],
        )
    raise NotFoundError(
        "No card matches --card", code="card_not_found", options=options
    )


def select_period(
    periods: list[Period], *, month: str | None, year: int | None
) -> Period:
    """The latest complete month by default; else the month asked for.

    Without a year, the most recent year that has the month. The site only
    offers about the last 12 months.
    """
    available = [p.as_dict() for p in periods]
    if month is None and year is None:
        for period in periods:
            if not period.current:
                return period
        # Never fall back to the partial current month without being asked.
        raise NotFoundError(
            "TfL offers no complete month yet. Ask for the current month "
            "explicitly with --month.",
            code="no_complete_month",
            available=available,
        )
    matches = [
        p
        for p in periods
        if (month is None or p.month == month) and (year is None or p.year == year)
    ]
    if not matches:
        raise NotFoundError(
            f"TfL does not offer a statement for {month or ''} {year or ''}".strip()
            + ". Only about the last 12 months are available.",
            code="statement_not_found",
            requested={"month": month, "year": year},
            available=available,
        )
    return matches[0]  # newest first


# -- the statement -----------------------------------------------------------


@dataclass(frozen=True)
class Day:
    date: str  # dd/mm/yyyy, as printed
    pence: int  # charged, in pence

    @property
    def display(self) -> str:
        sign = "-" if self.pence < 0 else ""
        return f"{sign}£{abs(self.pence) // 100}.{abs(self.pence) % 100:02d}"


def _pence(match: re.Match[str]) -> int:
    sign, pounds, pence = match.groups()
    value = int(pounds) * 100 + int(pence)
    return -value if sign else value


def _check_date(value: Any, period: Period, field: str) -> str:
    match = _DATE.match(value) if isinstance(value, str) else None
    if not match:
        raise ContractChangedError(
            f"A {field} date changed shape",
            code=f"{field}_shape_changed",
            value=str(value)[:20],
        )
    day, month, year = (int(g) for g in match.groups())
    if (year, month) != (period.year, MONTHS.index(period.month) + 1):
        raise ContractChangedError(
            f"A {field} date is outside {period.month} {period.year}",
            code="wrong_period",
            value=value,
        )
    if not 1 <= day <= monthrange(year, month)[1]:
        raise ContractChangedError(
            f"A {field} date is not a real date", code=f"{field}_shape_changed"
        )
    return value


def parse_page_days(raw: Any, period: Period) -> list[Day]:
    """The day headings on the Billing page: ``[{date, amount: "£2.20"}]``."""
    if not isinstance(raw, list):
        raise ContractChangedError(
            "The Billing page's day list is missing", code="days_shape_changed"
        )
    days = []
    for row in raw:
        date = _check_date(
            row.get("date") if isinstance(row, dict) else None, period, "days"
        )
        amount = row.get("amount")
        match = _AMOUNT.match(amount.strip()) if isinstance(amount, str) else None
        if not match:
            raise ContractChangedError(
                "A daily charge changed shape",
                code="days_shape_changed",
                value=str(amount)[:20],
            )
        days.append(Day(date=date, pence=_pence(match)))
    return days


def parse_csv(text: Any, period: Period) -> list[Day]:
    """TfL's CSV statement. Charges are negative there; a ``Day`` holds them positive.

    A positive amount would be a refund, or TfL flipping its sign convention.
    Neither has been seen live, and either way the page (which shows amounts
    unsigned) cannot tell them apart, so a positive amount is refused rather
    than guessed at: a wrong guess would put a wrong total in the filename.
    """
    if not isinstance(text, str):
        raise ContractChangedError(
            "The CSV statement is empty", code="csv_shape_changed"
        )
    lines = [
        line.strip() for line in text.replace("\r", "").split("\n") if line.strip()
    ]
    if not lines or tuple(c.strip() for c in lines[0].split(",")) != CSV_HEADER:
        raise ContractChangedError(
            "The CSV statement's header changed", code="csv_shape_changed"
        )
    days = []
    for line in lines[1:]:
        cells = [c.strip() for c in line.split(",")]
        if len(cells) != 2:
            raise ContractChangedError(
                "A CSV statement row changed shape", code="csv_shape_changed"
            )
        date = _check_date(cells[0], period, "csv")
        match = _CSV_AMOUNT.match(cells[1])
        if not match:
            raise ContractChangedError(
                "A CSV charge changed shape", code="csv_shape_changed"
            )
        if not match.group(1) and _pence(match):
            raise ContractChangedError(
                "TfL's CSV statement has a positive amount (a refund, or a change "
                "in TfL's sign convention); neither is supported until seen live",
                code="csv_credit_unverified",
                date=date,
            )
        days.append(Day(date=date, pence=-_pence(match)))
    return days


def check_days(page_days: list[Day], csv_days: list[Day]) -> None:
    """The page and TfL's CSV must list the same days and charges.

    Signs are compared too: ``parse_csv`` only lets charges through, so a
    page amount shown as negative is a disagreement, not a credit.
    """
    page = Counter((d.date, d.pence) for d in page_days)
    csv = Counter((d.date, d.pence) for d in csv_days)
    if page != csv:
        raise ContractChangedError(
            "The Billing page and TfL's CSV statement disagree",
            code="statement_mismatch",
            onlyOnPage=sorted(f"{d} {p}" for d, p in (page - csv).elements())[:10],
            onlyInCsv=sorted(f"{d} {p}" for d, p in (csv - page).elements())[:10],
        )


def date_key(day: Day) -> tuple[int, int, int]:
    """Sort key for a ``dd/mm/yyyy`` day: ``(year, month, day)``."""
    d, m, y = (int(part) for part in day.date.split("/"))
    return (y, m, d)


def total_pence(days: Iterable[Day]) -> int:
    return sum(d.pence for d in days)


def format_pence(pence: int) -> str:
    sign = "-" if pence < 0 else ""
    return f"{sign}{abs(pence) // 100}.{abs(pence) % 100:02d}"


@dataclass(frozen=True)
class DownloadName:
    card: str  # "Visa - 4321"
    last4: str


def parse_download_name(value: Any, card: Card, period: Period) -> DownloadName:
    """The "Visa - 4321 - November 2026 (Payments)" line above the download buttons."""
    match = (
        _DOWNLOAD_NAME.match(" ".join(value.split()))
        if isinstance(value, str)
        else None
    )
    if not match:
        raise ContractChangedError(
            "The statement download name changed shape", code="download_name_changed"
        )
    if (
        match["last4"] != card.last4
        or match["month"] != period.month
        or int(match["year"]) != period.year
    ):
        raise ContractChangedError(
            "The page shows a different card or month's statement",
            code="wrong_statement",
        )
    return DownloadName(card=match["card"], last4=match["last4"])


def statement_filename(card: Card, period: Period, total: int | None) -> str:
    """``TfL_Statement_November_2026_4321_GBP61.40.pdf``."""
    name = f"TfL_Statement_{period.month}_{period.year}_{card.last4}"
    if total is not None:
        name += f"_{CURRENCY}{format_pence(total)}"
    return name + ".pdf"


def sanity_warnings(period: Period, charges: list[Day]) -> list[str]:
    warnings = []
    if period.current:
        warnings.append(
            f"{period.month} {period.year} is not over yet, so this statement is "
            "partial and will change"
        )
    return warnings


# -- the PDF -----------------------------------------------------------------

# jsPDF writes text uncompressed, one ``(string) Tj`` per line.
_TJ = re.compile(rb"\(((?:\\.|[^\\)])*)\)\s*Tj", re.S)
_ESCAPE = re.compile(rb"\\([nrtbf()\\]|[0-7]{1,3})")
_ESCAPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}


def _unescape(raw: bytes) -> bytes:
    def one(match: re.Match[bytes]) -> bytes:
        code = match.group(1)
        if code in _ESCAPES:
            return _ESCAPES[code]
        if code.isdigit():
            return bytes([int(code, 8) & 0xFF])
        return code

    return _ESCAPE.sub(one, raw)


def pdf_strings(data: bytes) -> list[str]:
    """Every text string drawn in a jsPDF document, in order."""
    return [_unescape(m.group(1)).decode("latin-1") for m in _TJ.finditer(data)]


# A document a reader can open: jsPDF always writes these.
_STRUCTURE = (
    re.compile(rb"/Type\s*/Catalog\b"),
    re.compile(rb"/Type\s*/Pages\b"),
    re.compile(rb"%%EOF\s*$"),
)
_OBJECT = re.compile(rb"(?<![0-9])(\d+)\s+(\d+)\s+obj\b(.*?)\bendobj\b", re.S)
_PAGE = re.compile(rb"/Type\s*/Page\b")  # \b keeps /Pages out
_CONTENTS = re.compile(rb"/Contents\s*(\[[^\]]*\]|\d+\s+\d+\s+R)")
_REF = re.compile(rb"(\d+)\s+(\d+)\s+R")
_STREAM = re.compile(rb"\bstream\r?\n(.*?)\r?\n?endstream\b", re.S)


def page_contents(data: bytes) -> list[bytes] | None:
    """Each page's content streams, in file order, or ``None`` if unreadable.

    jsPDF writes every page as ``/Type /Page ... /Contents 4 0 R`` with the
    referenced object an uncompressed ``stream``. Text drawn anywhere else
    is not on a page, so it does not count. ``None`` when there is no page,
    or a page has no ``/Contents`` or names an object that is not a stream.
    """
    objects = {
        (int(m.group(1)), int(m.group(2))): m.group(3) for m in _OBJECT.finditer(data)
    }
    pages = [body for body in objects.values() if _PAGE.search(body)]
    if not pages:
        return None
    streams: list[bytes] = []
    for page in pages:
        contents = _CONTENTS.search(page)
        refs = _REF.findall(contents.group(1)) if contents else []
        if not refs:
            return None
        for num, gen in refs:
            stream = _STREAM.search(objects.get((int(num), int(gen)), b""))
            if stream is None:
                return None
            streams.append(stream.group(1))
    return streams


def has_pdf_structure(data: bytes) -> bool:
    """A catalog, a page tree, pages whose content streams exist, a final ``%%EOF``."""
    return all(p.search(data) for p in _STRUCTURE) and page_contents(data) is not None


def date_range_text(period: Period) -> str:
    """``01/11/2026 to 30/11/2026``; only the start for the unfinished month."""
    month = MONTHS.index(period.month) + 1
    start = f"01/{month:02d}/{period.year} to "
    if period.current:
        return start  # TfL's end date for a partial month is not verified
    last = monthrange(period.year, month)[1]
    return f"{start}{last:02d}/{month:02d}/{period.year}"


def daily_headings(strings: list[str]) -> Counter[tuple[str, str]]:
    """Each date string and the amount drawn straight after it (the day's total)."""
    return Counter(
        (strings[i], strings[i + 1])
        for i in range(len(strings) - 1)
        if _DATE.match(strings[i]) and _AMOUNT.match(strings[i + 1])
    )


def pdf_checks(
    data: bytes, name: DownloadName, period: Period, days: list[Day]
) -> dict[str, bool]:
    # Only text drawn on a page counts, so stray operators outside the
    # pages' content streams cannot make a broken file pass.
    strings = pdf_strings(b"\n".join(page_contents(data) or []))
    expected_range = date_range_text(period)
    expected_days = Counter((d.date, d.display) for d in days)
    return {
        "hasStructure": has_pdf_structure(data),
        "hasText": bool(strings),
        "hasTitle": PDF_TITLE in strings,
        "hasCard": name.card in strings,
        "hasDateRange": any(
            s == expected_range or (period.current and s.startswith(expected_range))
            for s in strings
        ),
        # Each date paired with its own total, so swapped totals fail.
        "hasEveryDay": daily_headings(strings) == expected_days,
    }


def check_pdf(data: bytes, name: DownloadName, period: Period, days: list[Day]) -> None:
    checks = pdf_checks(data, name, period, days)
    failed = [k for k, ok in checks.items() if not ok]
    if failed:
        raise PdfInvalidError(
            "The downloaded PDF does not show this statement",
            code="pdf_mismatch",
            failed=failed,
        )
