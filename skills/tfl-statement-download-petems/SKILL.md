---
name: tfl-statement-download-petems
description: >-
  Download and verify TfL (Transport for London) contactless payment
  statements as PDFs using the bundled tfl-statement CLI, which drives a
  dedicated Patchright browser profile on contactless.tfl.gov.uk, cross-checks
  the month's daily charges against TfL's CSV, and saves TfL's own "Payment
  Statement" PDF. Use this skill whenever the user wants to download, grab,
  fetch, or save a TfL invoice, receipt, statement, or travel bill for a
  contactless card (Tube, bus, DLR, Overground, Elizabeth line fares),
  including for expense or travel reimbursement claims. Oyster card history
  is not covered.
license: MIT
allowed-tools:
  - Bash
  - Read
---

# Download a TfL contactless payment statement PDF

When the user asks for a TfL invoice, receipt or statement, follow these steps.

TfL does not issue invoices. For a contactless card it issues a monthly
**Payment Statement**: every day the card was charged, with the journeys and
the day's total. That is the document for an expense claim, and what this
skill downloads.

The work is done by `tfl-statement`, a small Python CLI in this skill's
`tfl-statement/` directory. It drives its own Patchright Chromium on a
dedicated profile (`~/.tfl-statement/profile`), opens the card's
"Journey & payment history" page for the month, and checks the daily charges
against TfL's CSV statement. It then clicks TfL's "Download PDF format"
button, checks the PDF it produces names the card and month and lists every
day, and only then saves it.

All the shape checks (card and month selects, day rows, CSV, download name,
PDF text) live in `tfl-statement/tfl_statement/contract.py`. See
`references/tfl-contactless-pages.md` for the URLs and page shapes the CLI
depends on.

## Prerequisites

- **tfl-statement on PATH.** Check with `command -v tfl-statement`. If it is
  missing, ask the user to install it (it needs `uv`):

  ```bash
  uv tool install --editable "<this skill's base directory>/tfl-statement"
  ```

  ```bash
  tfl-statement install-browser
  ```

  If the user would rather not install it, run every command below as
  `uv run --project "<this skill's base directory>/tfl-statement" tfl-statement ...`
  instead.
- **A TfL session in the tfl-statement profile.** Created by the user with
  `tfl-statement login` (see step 3). It carries across runs, but TfL ends it
  after a while (it had expired about 40 minutes after the last use when
  tested), so expect to ask the user to log in again when some time has
  passed. Run several months back to back in one go.
- **poppler** for PDF verification (`brew install poppler` on macOS,
  `apt-get install poppler-utils` on Linux).

## Steps

### 1. Parse user request

Determine:

- **Target month(s)**: Default to the latest complete month (last month) if
  not specified. Multiple months are supported: run the CLI once per month.
  TfL only offers about the last 12 months.
- **Card**: Only needed if the account has more than one contactless card.
  It is the card's last four digits.
- **Save location**: Default to `~/Desktop/` if not specified.

**Current month note**: the current month's statement is partial until the
month ends, and TfL can still add or adjust charges for the last few days.
If the user asks for it, say so and confirm they still want it (the CLI
adds a warning too).

Confirm parameters with the user before proceeding.

### 2. Download the statement

Run one of these via Bash. Each opens a browser window briefly and closes it
again. Expect it to take 15 to 45 seconds. Pass the save location in
**single** quotes so spaces, `$`, backticks and parentheses stay literal. The
CLI expands a leading `~` itself, so `'~/Desktop'` works. If the path contains
a single quote, write it as `'\''` inside the quotes.

```bash
tfl-statement download --latest --out '<SAVE_LOCATION>'
```

```bash
tfl-statement download --month November --year 2026 --out '<SAVE_LOCATION>'
```

```bash
tfl-statement download --month November --year 2026 --card 4321 --out '<SAVE_LOCATION>'
```

On success it prints one JSON object on stdout:

```json
{
  "path": "/Users/me/Desktop/TfL_Statement_November_2026_4321_GBP43.60.pdf",
  "bytes": 20621,
  "month": "November",
  "year": 2026,
  "card": "Visa - 4321",
  "total": "43.60",
  "currency": "GBP",
  "days": [
    {"date": "27/11/2026", "amount": "2.20"},
    {"date": "09/11/2026", "amount": "15.50"}
  ],
  "warnings": []
}
```

`days` is newest first; `total` is the net charge from TfL's CSV. Keep
`card`, `total` and the first `days` entry for step 5. Mention any `warnings`
to the user (a partial current month).

To see what exists without downloading, `tfl-statement list` prints
`{"cards": [{last4, label}], "periods": [{value, month, year, current}]}`,
newest month first. It does not say which months have charges; a month with
none fails with `no_payments`.

On failure it prints a JSON error on stderr and exits non-zero. Act on the exit
code.

### 3. Handle failures by exit code

- **3, not logged in.** The profile has no live TfL session. Ask the user to
  sign in themselves, in their own terminal or with the `!` prefix in Claude
  Code:

  ```bash
  ! tfl-statement login --timeout 0
  ```

  A browser window opens on TfL's sign-in page; they sign in there and the
  command returns once their account loads. Never type, ask for, or handle
  the user's credentials. Once they say it worked, re-run the same `download`
  command.
- **4, profile busy.** Another `tfl-statement` run (or a leftover Chromium)
  holds the profile. Tell the user, wait for it to finish, and retry. Do not
  delete any lock file.
- **6, nothing to download.** Read `error`:
  - `no_payments`: the card had no charges that month, so TfL has no
    statement for it. Tell the user; offer another month from
    `details.available`.
  - `statement_not_found`: TfL does not offer that month (older than about
    12 months, or in the future). Show `details.available` and ask the user
    to pick. Do not guess.
  - `ambiguous_card`: the account has several cards. Show `details.options`
    (`last4`, `label`) and ask which, then re-run with `--card <last4>`.
  - `card_not_found`: no card ends in those digits. Show `details.options`.
  - `duplicate_last4`: two cards share the last four digits. The CLI cannot
    tell them apart; the user can hide one on the TfL site, or download that
    statement there.
  - `no_cards`: no contactless card is registered on the account.
  - `no_complete_month`: TfL offers only the current, unfinished month.
    Ask whether they want that partial statement, and if so re-run with
    `--month <current month>`.
- **5, 7 or 9.** See step 4.
- **8, browser shutdown unconfirmed.** The statement may well have been saved
  (stdout will say so), but a Chromium may still be running on the profile.
  Ask the user to check and quit it before the next run.
- **10, output exists.** A file of that name is already at the save location.
  Ask the user whether to overwrite it, save elsewhere, or skip. Re-run with
  `--overwrite` only if they say to overwrite. Never report the existing file
  as the new download.

### 4. Diagnostics on failure

For exit codes 5 (site changed), 7 (the PDF was not plausible) and 9
(unexpected status or network failure), the CLI has already saved a redacted
request log under `~/.tfl-statement/diagnostics/`. Its path is in
`details.diagnostics`. The log holds URL paths with ids replaced, status codes
and redacted headers: no cookies or bodies. No screenshot is saved, because
the statement page shows the user's name and address.

1. Report the error code (for example `statement_mismatch` with
   `details.onlyOnPage` / `details.onlyInCsv`, `pdf_mismatch` with
   `details.failed`, `days_shape_changed`, `no_download`) and the diagnostics
   path to the user.
2. For `network_error`, `no_download` or `navigation_*`, retry once before
   reporting.
3. Point the user at `references/tfl-contactless-pages.md`. The snapshot may
   be out of date and need checking against the live site, with matching
   changes in `tfl-statement/tfl_statement/contract.py` and `site.py`.

### 5. Verify the PDF

1. Run, substituting `card`, the month's first day (`01/MM/YYYY`), the newest
   day's `date` and its `amount` from step 2, and the `path`. Every value but
   the path has already passed a strict pattern in the CLI (the card is
   letters, spaces, ` - ` and four digits; dates are `dd/mm/yyyy`; amounts are
   digits and a dot), so none can contain a quote. Quote the path exactly as
   in step 2, writing any single quote in it as `'\''`:

   ```bash
   txt=$(pdftotext -layout '<PATH>' - 2>/dev/null)
   ok=1
   for needle in 'Payment Statement' '<CARD>' '<01/MM/YYYY> to' '<NEWEST_DATE>' '£<NEWEST_AMOUNT>'; do
     printf '%s' "$txt" | grep -qF -- "$needle" || { echo "MISSING: $needle"; ok=0; }
   done
   [ "$ok" = 1 ] && echo VERIFY_OK
   ```

2. **Do not open the PDF with the Read tool, and never print `$txt`.** The
   statement shows the card holder's name, postal address and TfL card
   reference number, and the check above needs none of them in your context.
   The CLI has already checked the PDF's structure, title, card, full date
   range and every day's total before saving it. If the user wants to see
   it, tell them the path and let them open it themselves.
3. Report:
   - File saved to: `<path>`
   - Statement: `<Month Year>`, card `<card>`
   - Total charged: `£<total>` over `<n>` days
   - Verification: `VERIFY_OK`, or what was missing

If verification fails, warn the user with specifics and ask whether to keep the
file. The CLI already checked the PDF's text before saving, so a failure here
usually means a poppler problem.

## File naming

The CLI names the file; do not rename it.

- `TfL_Statement_<Month>_<Year>_<last4>_GBP<total>.pdf`, for example
  `TfL_Statement_November_2026_4321_GBP43.60.pdf`

## Error handling

| Exit | Error code(s) | Action |
| ---- | ------------- | ------ |
| n/a | `tfl-statement: command not found` | Install it (Prerequisites), or use the `uv run --project` form |
| 3 | `no_profile` | First run. Ask the user to run `! tfl-statement login --timeout 0` |
| 3 | `redirected_to_sign_in`, `not_signed_in`, `csv_unauthorized` | Session expired. Ask the user to run `! tfl-statement login --timeout 0`, then retry |
| 3 | `login_timeout` | (From `login`.) The user did not finish signing in. They can re-run it with `--timeout 0` for no limit |
| 3 | `session_not_saved` | (From `login`.) Signed in, but the session could not be saved for the next run. Ask the user to run login again |
| 4 | `profile_busy`, `profile_busy_stray_chromium` | Another run holds the profile. Wait and retry; never delete lock files |
| 5 | `signed_in_marker_missing` | Signed in, but TfL moved the sign-out form the CLI looks for. Do not ask the user to log in again (it would not help). Report with diagnostics (step 4) |
| 5 | `billing_page_unrecognised`, `card_shape_changed`, `period_shape_changed`, `days_shape_changed`, `csv_shape_changed`, `download_name_changed`, `pdf_button_missing` | The Billing page or CSV changed shape. Report with diagnostics (step 4) |
| 5 | `statement_mismatch` | The page and TfL's CSV disagree (`details.onlyOnPage`, `details.onlyInCsv`). Nothing was saved. Retry once (TfL may have been mid-update), then report |
| 5 | `csv_credit_unverified` | TfL's CSV has a positive amount on `details.date`. It may be a refund or a change in TfL's sign convention; the CLI cannot tell which, so do not call it either. Nothing was saved. Ask the user to download this month by hand from the TfL site, and report it |
| 5 | `wrong_statement`, `wrong_period`, `wrong_download`, `invalid_identifier` | The page or download was for a different card or month. Nothing was saved. Report |
| 6 | `no_payments` | No charges that month. Offer another month |
| 6 | `statement_not_found` | Show `details.available` and ask the user to pick |
| 6 | `ambiguous_card`, `card_not_found` | Show `details.options`, ask which, re-run with `--card <last4>` |
| 6 | `duplicate_last4`, `no_cards` | Explain; nothing the CLI can download |
| 6 | `no_complete_month` | Only the partial current month exists. Ask, then re-run with `--month` |
| 7 | `pdf_mismatch` | The PDF was not a complete document, or did not show the title, card, date range, or each day with its own total (`details.failed`). Nothing was saved. Report |
| 7 | `no_download`, `download_failed`, `pdf_not_pdf`, `pdf_too_small`, `pdf_too_large` | The PDF button produced no usable file. Retry once, then report |
| 8 | `browser_shutdown_unconfirmed` | Chromium may still be running on `~/.tfl-statement/profile`. Ask the user to quit it before the next run |
| 9 | `network_error`, `csv_failed`, `navigation_*` | Site unreachable or an unexpected status. Retry once, then report |
| 9 | `browser_closed` | The browser window was closed mid-run. Retry and leave the window alone |
| 9 | `browser_error` | The browser failed mid-run (fetching the CSV or the PDF). Retry once, then report |
| 10 | `output_exists` | Ask: overwrite (re-run with `--overwrite`), save elsewhere, or skip |
| n/a | `MISSING:` lines in step 5 | Warn the user with specifics; ask whether to keep the file |
