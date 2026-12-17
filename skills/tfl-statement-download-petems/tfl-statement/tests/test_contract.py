"""The pure TfL contract: selects, day rows, CSV, download name, PDF text, filenames."""

from __future__ import annotations

from datetime import date

import pytest
from skill_browser.errors import (
    ContractChangedError,
    InvalidIdentifierError,
    NotFoundError,
    PdfInvalidError,
)

from tfl_statement import contract
from tfl_statement.contract import Card, Day, DownloadName, Period

CARD = "0123456789abcdef0123456789abcdef"
CARD2 = "fedcba9876543210fedcba9876543210"
NOV = Period(value="11|2026", month="November", year=2026, current=False)
DEC = Period(value="12|2026", month="December", year=2026, current=True)

PERIOD_OPTIONS = [
    {"value": "7", "text": "Last 7 days only"},
    {"value": "12|2026", "text": "This month"},
    {"value": "11|2026", "text": "November 2026"},
    {"value": "10|2026", "text": "October 2026"},
    {"value": "12|2025", "text": "December 2025"},
]

CSV = (
    "Date,Daily Charge (GBP)\r\n"
    "09/11/2026,-15.50\r\n"
    "13/11/2026,-15.50\r\n"
    "27/11/2026,-2.20\r\n"
)


def card(cid=CARD, last4="4321"):
    return Card(id=cid, last4=last4, label=f"ending in {last4}")


# -- identifiers and urls ----------------------------------------------------


def test_billing_and_csv_paths_are_built_from_guarded_parts():
    assert contract.billing_path() == "/NewStatements/Billing"
    assert contract.billing_path(CARD, "11|2026") == (
        f"/NewStatements/Billing?CardDisplayId={CARD}&Period=11%7C2026"
    )
    assert contract.csv_path(CARD, "1|2026") == (
        f"/NewStatements/DownloadBillingCsv?Period=1%7C2026&CardDisplayId={CARD}"
    )
    for bad_card, bad_period in (
        ("../x", "11|2026"),
        (CARD.upper(), "11|2026"),
        (CARD, "13|2026"),
        (CARD, "11|2026&x=1"),
        (CARD, "7"),
    ):
        with pytest.raises(InvalidIdentifierError):
            contract.billing_path(bad_card, bad_period)


def test_period_value():
    assert contract.period_value("November", 2026) == "11|2026"
    assert contract.period_value("January", 2026) == "1|2026"
    with pytest.raises(InvalidIdentifierError):
        contract.period_value("Smarch", 2026)


def test_card_arg_shapes():
    assert contract.is_last4("4321") and not contract.is_last4("789")


# -- cards -------------------------------------------------------------------


def test_parse_cards():
    cards = contract.parse_cards([{"value": CARD, "text": " ending in 4321 "}])
    assert cards == [Card(id=CARD, last4="4321", label="ending in 4321")]


@pytest.mark.parametrize(
    "odd",
    [{"value": None, "text": "ending in 1111"}, {"value": CARD2}, "junk"],
)
def test_odd_options_reject_the_whole_select(odd):
    good_card = {"value": CARD, "text": "ending in 4321"}
    with pytest.raises(ContractChangedError) as info:
        contract.parse_cards([good_card, odd])
    assert info.value.code == "card_shape_changed"
    with pytest.raises(ContractChangedError) as info:
        contract.parse_periods([*PERIOD_OPTIONS, odd])
    assert info.value.code == "period_shape_changed"


def test_parse_cards_refuses_odd_shapes():
    with pytest.raises(ContractChangedError) as info:
        contract.parse_cards(None)
    assert info.value.code == "billing_page_unrecognised"
    with pytest.raises(ContractChangedError) as info:
        contract.parse_cards([{"value": "abc", "text": "ending in 4321"}])
    assert info.value.code == "card_shape_changed"


def test_select_card():
    one, two = card(), card(CARD2, "1111")
    assert contract.select_card([one], None) == one
    assert contract.select_card([one, two], "1111") == two
    assert one.as_dict() == {"last4": "4321", "label": "ending in 4321"}
    for cards, wanted, code in (
        ([], None, "no_cards"),
        ([one, two], None, "ambiguous_card"),
        ([one, card(CARD2, "4321")], "4321", "duplicate_last4"),
        ([one], CARD, "card_not_found"),
        ([one], "0000", "card_not_found"),
    ):
        with pytest.raises(NotFoundError) as info:
            contract.select_card(cards, wanted)
        assert info.value.code == code


# -- periods -----------------------------------------------------------------


def test_parse_periods_skips_last_7_days_and_flags_this_month():
    periods = contract.parse_periods(PERIOD_OPTIONS)
    assert [p.value for p in periods] == ["12|2026", "11|2026", "10|2026", "12|2025"]
    assert periods[0].current and periods[0].month == "December"
    assert not any(p.current for p in periods[1:])


def test_unfinished_month_is_current_whatever_its_label():
    # TfL relabels "This month" as "December 2026": still partial, so
    # --latest must skip it rather than take it as complete.
    options = [
        {"value": "12|2026", "text": "December 2026"},
        {"value": "11|2026", "text": "November 2026"},
    ]
    periods = contract.parse_periods(options, today=date(2026, 12, 17))
    assert [p.current for p in periods] == [True, False]
    latest = contract.select_period(periods, month=None, year=None)
    assert latest.value == "11|2026"
    # Once December is over in London, the same label is a complete month.
    after = contract.parse_periods(options, today=date(2027, 1, 1))
    assert not any(p.current for p in after)


def test_parse_periods_refuses_label_mismatch():
    with pytest.raises(ContractChangedError) as info:
        contract.parse_periods([{"value": "11|2026", "text": "October 2026"}])
    assert info.value.code == "period_shape_changed"
    with pytest.raises(ContractChangedError):
        contract.parse_periods([{"value": "7", "text": "Last 7 days only"}])


def test_select_period():
    periods = contract.parse_periods(PERIOD_OPTIONS)
    assert contract.select_period(periods, month=None, year=None).value == "11|2026"
    assert contract.select_period(periods, month="December", year=None).value == (
        "12|2026"
    )
    assert contract.select_period(periods, month="December", year=2025).value == (
        "12|2025"
    )
    assert contract.select_period(periods, month=None, year=2025).value == "12|2025"
    with pytest.raises(NotFoundError) as info:
        contract.select_period(periods, month="March", year=2024)
    assert info.value.code == "statement_not_found"
    assert len(info.value.details["available"]) == 4


def test_latest_never_falls_back_to_the_partial_month():
    with pytest.raises(NotFoundError) as info:
        contract.select_period([DEC], month=None, year=None)
    assert info.value.code == "no_complete_month"
    assert contract.select_period([DEC], month="December", year=None) == DEC


def test_parse_periods_refuses_an_unknown_value_among_good_ones():
    options = [
        {"value": "7", "text": "Last 7 days only"},
        {"value": "12|2026", "text": "This month"},
        {"value": "2026-11", "text": "November 2026"},
        {"value": "10|2026", "text": "October 2026"},
    ]
    with pytest.raises(ContractChangedError) as info:
        contract.parse_periods(options)
    assert info.value.code == "period_shape_changed"


# -- days and CSV ------------------------------------------------------------


def test_parse_page_days():
    days = contract.parse_page_days(
        [
            {"date": "27/11/2026", "amount": "£2.20"},
            {"date": "09/11/2026", "amount": " £15.50"},
        ],
        NOV,
    )
    assert days == [Day("27/11/2026", 220), Day("09/11/2026", 1550)]
    assert days[1].display == "£15.50"
    assert Day("01/11/2026", -220).display == "-£2.20"


@pytest.mark.parametrize(
    ("row", "code"),
    [
        ({"date": "2026-11-27", "amount": "£2.20"}, "days_shape_changed"),
        ({"date": "27/10/2026", "amount": "£2.20"}, "wrong_period"),
        ({"date": "31/11/2026", "amount": "£2.20"}, "days_shape_changed"),
        ({"date": "27/11/2026", "amount": "2.20"}, "days_shape_changed"),
        ({"date": "27/11/2026", "amount": None}, "days_shape_changed"),
        ("junk", "days_shape_changed"),
    ],
)
def test_parse_page_days_refuses(row, code):
    with pytest.raises(ContractChangedError) as info:
        contract.parse_page_days([row], NOV)
    assert info.value.code == code


def test_parse_csv():
    days = contract.parse_csv(CSV, NOV)
    assert days == [
        Day("09/11/2026", 1550),
        Day("13/11/2026", 1550),
        Day("27/11/2026", 220),
    ]
    assert contract.total_pence(days) == 3320


@pytest.mark.parametrize(
    "rows",
    [
        # A refund among charges.
        "09/11/2026,-15.50\n10/11/2026,2.20\n",
        # TfL flipping to positive charges.
        "09/11/2026,15.50\n13/11/2026,15.50\n27/11/2026,2.20\n",
    ],
)
def test_parse_csv_refuses_positive_amounts(rows):
    with pytest.raises(ContractChangedError) as info:
        contract.parse_csv("Date,Daily Charge (GBP)\n" + rows, NOV)
    assert info.value.code == "csv_credit_unverified"


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "<html>sign in</html>",
        "Date,Amount\n09/11/2026,-1.00\n",
        "Date,Daily Charge (GBP)\n09/11/2026,-1.00,extra\n",
        "Date,Daily Charge (GBP)\n09/11/2026,£1.00\n",
    ],
)
def test_parse_csv_refuses(text):
    with pytest.raises(ContractChangedError) as info:
        contract.parse_csv(text, NOV)
    assert info.value.code == "csv_shape_changed"


def test_check_days_matches_regardless_of_order():
    page = [Day("27/11/2026", 220), Day("13/11/2026", 1550), Day("09/11/2026", 1550)]
    contract.check_days(page, contract.parse_csv(CSV, NOV))


def test_check_days_mismatch_names_the_difference():
    page = [Day("27/11/2026", 220), Day("13/11/2026", 1550)]
    with pytest.raises(ContractChangedError) as info:
        contract.check_days(page, contract.parse_csv(CSV, NOV))
    assert info.value.code == "statement_mismatch"
    assert info.value.details["onlyInCsv"] == ["09/11/2026 1550"]


# -- download name and filename ----------------------------------------------


def test_parse_download_name():
    name = contract.parse_download_name(
        "Visa - 4321 - November 2026 (Payments)", card(), NOV
    )
    assert name == DownloadName(card="Visa - 4321", last4="4321")


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (None, "download_name_changed"),
        ("Visa - 4321 - November 2026", "download_name_changed"),
        ("Visa - 1111 - November 2026 (Payments)", "wrong_statement"),
        ("Visa - 4321 - October 2026 (Payments)", "wrong_statement"),
    ],
)
def test_parse_download_name_refuses(text, code):
    with pytest.raises(ContractChangedError) as info:
        contract.parse_download_name(text, card(), NOV)
    assert info.value.code == code


def test_filename_and_warnings():
    assert contract.statement_filename(card(), NOV, 6140) == (
        "TfL_Statement_November_2026_4321_GBP61.40.pdf"
    )
    assert contract.statement_filename(card(), NOV, None) == (
        "TfL_Statement_November_2026_4321.pdf"
    )
    assert contract.format_pence(-5) == "-0.05"
    assert contract.sanity_warnings(NOV, [Day("09/11/2026", 1550)]) == []
    assert "partial" in contract.sanity_warnings(DEC, [])[0]


def test_check_days_compares_signs():
    # A page amount shown as negative does not match a CSV charge.
    page = [
        Day("09/11/2026", 1550),
        Day("13/11/2026", 1550),
        Day("27/11/2026", -220),
    ]
    with pytest.raises(ContractChangedError) as info:
        contract.check_days(page, contract.parse_csv(CSV, NOV))
    assert info.value.code == "statement_mismatch"


def test_date_key_orders_by_calendar():
    days = [Day("09/11/2026", 1), Day("27/10/2026", 1), Day("13/11/2026", 1)]
    assert [d.date for d in sorted(days, key=contract.date_key)] == [
        "27/10/2026",
        "09/11/2026",
        "13/11/2026",
    ]


# -- PDF text ----------------------------------------------------------------


def jspdf(*lines: str) -> bytes:
    body = "\n".join(
        "BT /F1 10 Tf 1 0 0 1 40 700 Tm ("
        + s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        + ") Tj ET"
        for s in lines
    )
    stream = body.encode("latin-1")
    return (
        b"%PDF-1.3\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )


def loose_pdf(*lines: str) -> bytes:
    """The right objects, but the page has no /Contents and the text is loose."""
    body = "\n".join(f"BT ({s}) Tj ET" for s in lines)
    return (
        b"%PDF-1.3\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R >> endobj\n"
        + body.encode("latin-1")
        + b"\n%%EOF\n"
    )


NAME = DownloadName(card="Visa - 4321", last4="4321")
DAYS = [Day("27/11/2026", 220), Day("13/11/2026", 1550)]
GOOD = (
    "Payment Statement",
    "Card:",
    "Visa - 4321",
    "Date range:",
    "01/11/2026 to 30/11/2026",
    "27/11/2026",
    "£2.20",
    "Kings Cross St Pancras (Underground) to Liverpool Street",
    "13/11/2026",
    "£15.50",
)


def test_pdf_strings_unescape():
    strings = contract.pdf_strings(jspdf("a (b) c", "back\\slash", "£1.00"))
    assert strings == ["a (b) c", "back\\slash", "£1.00"]
    assert contract.pdf_strings(b"(caf\\351) Tj") == ["café"]


def test_check_pdf_passes():
    contract.check_pdf(jspdf(*GOOD), NAME, NOV, DAYS)


@pytest.mark.parametrize(
    ("drop", "failed"),
    [
        ("Payment Statement", ["hasTitle"]),
        ("Visa - 4321", ["hasCard"]),
        ("01/11/2026 to 30/11/2026", ["hasDateRange"]),
        ("£15.50", ["hasEveryDay"]),
    ],
)
def test_check_pdf_names_what_is_missing(drop, failed):
    lines = [s for s in GOOD if s != drop]
    with pytest.raises(PdfInvalidError) as info:
        contract.check_pdf(jspdf(*lines), NAME, NOV, DAYS)
    assert info.value.code == "pdf_mismatch"
    assert info.value.details["failed"] == failed


def test_check_pdf_compressed_has_no_text():
    with pytest.raises(PdfInvalidError) as info:
        contract.check_pdf(b"%PDF-1.3\n/Filter /FlateDecode\nstream x", NAME, NOV, DAYS)
    assert "hasText" in info.value.details["failed"]


def test_check_pdf_refuses_swapped_daily_totals():
    lines = list(GOOD)
    a, b = lines.index("£2.20"), lines.index("£15.50")
    lines[a], lines[b] = lines[b], lines[a]
    with pytest.raises(PdfInvalidError) as info:
        contract.check_pdf(jspdf(*lines), NAME, NOV, DAYS)
    assert info.value.details["failed"] == ["hasEveryDay"]


def test_check_pdf_refuses_a_total_only_present_as_a_fare():
    # 13/11 has no total of its own; £15.50 appears only as a journey fare.
    lines = [s for s in GOOD if s != "£15.50"] + ["Bank to Stratford", "£15.50"]
    with pytest.raises(PdfInvalidError) as info:
        contract.check_pdf(jspdf(*lines), NAME, NOV, DAYS)
    assert info.value.details["failed"] == ["hasEveryDay"]


def test_check_pdf_refuses_a_wrong_end_date():
    lines = [s.replace("30/11/2026", "29/11/2026") for s in GOOD]
    with pytest.raises(PdfInvalidError) as info:
        contract.check_pdf(jspdf(*lines), NAME, NOV, DAYS)
    assert info.value.details["failed"] == ["hasDateRange"]


def test_current_month_checks_only_the_start_date():
    dec = [Day("02/12/2026", 300)]
    lines = ["Payment Statement", "Visa - 4321", "01/12/2026 to 07/12/2026"]
    contract.check_pdf(jspdf(*lines, "02/12/2026", "£3.00"), NAME, DEC, dec)
    assert contract.date_range_text(DEC) == "01/12/2026 to "
    assert contract.date_range_text(NOV) == "01/11/2026 to 30/11/2026"


def test_check_pdf_refuses_text_without_document_structure():
    raw = b"%PDF-1.3\n" + b"\n".join(
        b"(" + s.encode("latin-1").replace(b"(", b"\\(").replace(b")", b"\\)") + b") Tj"
        for s in GOOD
    )
    with pytest.raises(PdfInvalidError) as info:
        contract.check_pdf(raw, NAME, NOV, DAYS)
    assert info.value.details["failed"][0] == "hasStructure"


def test_check_pdf_refuses_text_outside_page_content():
    with pytest.raises(PdfInvalidError) as info:
        contract.check_pdf(loose_pdf(*GOOD), NAME, NOV, DAYS)
    assert info.value.details["failed"][:2] == ["hasStructure", "hasText"]


def test_page_contents_follows_each_page_to_its_stream():
    assert contract.page_contents(jspdf("a")) == [
        b"BT /F1 10 Tf 1 0 0 1 40 700 Tm (a) Tj ET"
    ]
    assert contract.page_contents(loose_pdf("a")) is None
    # /Contents naming an object that is not a stream.
    broken = jspdf("a").replace(b"/Contents 4 0 R", b"/Contents 9 0 R")
    assert contract.page_contents(broken) is None


def test_download_name_card_is_letters_and_spaces_only():
    for text in (
        "Visa' ; rm -rf ~ ; ' - 4321 - November 2026 (Payments)",
        "Visa $(id) - 4321 - November 2026 (Payments)",
    ):
        with pytest.raises(ContractChangedError) as info:
            contract.parse_download_name(text, card(), NOV)
        assert info.value.code == "download_name_changed"
    amex = contract.parse_download_name(
        "American Express - 4321 - November 2026 (Payments)", card(), NOV
    )
    assert amex.card == "American Express - 4321"
