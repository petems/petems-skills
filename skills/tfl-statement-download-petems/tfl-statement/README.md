# tfl-statement

A small CLI that saves a TfL contactless card's monthly **Payment Statement**
as a PDF. It drives its own
[Patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python)
Chromium on a dedicated profile (`~/.tfl-statement/profile`), never your
everyday Chrome and never a `--remote-debugging-port` instance.

The browser plumbing (profile lease, human login, exit codes, redacted
diagnostics, atomic writes) comes from the shared
[`skill-browser`](../../../packages/skill-browser) package.

TfL builds the statement PDF in the page (jsPDF) when you click "Download PDF
format". The CLI opens the card's payment history for the month, checks the
daily charges against TfL's CSV statement, clicks the button, takes the
browser download, and checks the PDF names the card and month and lists every
day before saving it.

## Install

```bash
uv tool install --editable /path/to/petems-skills/skills/tfl-statement-download-petems/tfl-statement
```

```bash
tfl-statement install-browser
```

## Use

```bash
tfl-statement login
```

```bash
tfl-statement list
```

```bash
tfl-statement download --latest --out ~/Desktop
```

```bash
tfl-statement download --month November --year 2026 --out ~/Documents/receipts
```

```bash
tfl-statement download --month nov --card 4321
```

`login` always opens a visible window and waits (15 minutes by default,
`--timeout 0` for no limit) while you sign in. It never sees or types your
password. TfL's sign-in cookies have no expiry date, so Chromium would drop
them on exit; the CLI keeps them in `~/.tfl-statement/session-cookies.json`
(mode 0600) so the next run is still signed in, and `login` fails with
`session_not_saved` if that file was not written. TfL still ends the session
after a while (it had expired about 40 minutes after the last use when
tested), so expect to run `login` again after a gap.

`list` and `download` open a window too; pass `--headless` (or set
`TFL_STATEMENT_HEADLESS=1`) to hide it. Headless has not been verified against
the live site.

`--latest` (the default) is the most recent complete month; it never falls
back to the unfinished current month (ask for that with `--month`). `--card` is the
card's last four digits, and is only needed when the account has more than
one contactless card. TfL changes its card ids on every sign-in, so they are
never printed or accepted.

`download` writes `TfL_Statement_<Month>_<Year>_<last4>_GBP<total>.pdf` (mode
0600, atomically), refuses to replace an existing file unless given
`--overwrite`, and prints `{path, bytes, month, year, card, total, currency,
days, warnings}`. `total` and `days` come from TfL's CSV. A month whose CSV has a
positive amount is refused with `csv_credit_unverified`. That amount may be a
refund or a change in TfL's sign convention; neither has been seen, and the CLI
cannot tell them apart, so it saves nothing rather than guess. Download that
month by hand from the TfL site.

## Exit codes

| Code | Error | Meaning |
| ---- | ----- | ------- |
| 0 | | Success |
| 2 | | Bad arguments |
| 3 | `no_profile`, `redirected_to_sign_in`, `not_signed_in`, `csv_unauthorized`, `session_not_saved` | No usable session. Run `tfl-statement login` |
| 4 | `profile_busy`, `profile_busy_stray_chromium` | Another `tfl-statement` (or a leftover Chromium) holds the profile |
| 5 | `*_shape_changed`, `billing_page_unrecognised`, `signed_in_marker_missing`, `statement_mismatch`, `csv_credit_unverified`, `wrong_statement`, `wrong_download`, ... | The site changed. See `../references/tfl-contactless-pages.md` |
| 6 | `no_payments`, `statement_not_found`, `no_complete_month`, `ambiguous_card`, `card_not_found`, `duplicate_last4`, `no_cards` | Nothing (or more than one thing) matches; `details` says what exists |
| 7 | `pdf_mismatch`, `no_download`, `download_failed`, `pdf_not_pdf`, `pdf_too_small`, `pdf_too_large` | The PDF was missing or not this statement |
| 8 | `browser_shutdown_unconfirmed` | Chromium may still be running on the profile |
| 9 | `network_error`, `csv_failed`, `navigation_*`, `browser_closed`, `browser_error` | Unexpected status, the network failed, or the browser failed mid-run |
| 10 | `output_exists` | The file exists; re-run with `--overwrite` to replace it |

Errors are JSON on stderr. For exit codes 5, 7 and 9 a redacted request log
(paths with ids replaced, status codes, redacted headers, no bodies) is written
under `~/.tfl-statement/diagnostics/` and listed in `details.diagnostics`.
No screenshot is taken, because the statement page shows your name and address.

## Develop

From the repo root (a uv workspace, so `skill-browser` resolves locally):

```bash
uv run --package tfl-statement --group dev pytest skills/tfl-statement-download-petems/tfl-statement
```

The `browser` tests run a real Chromium against a local fake of the
contactless site. Point `TFL_STATEMENT_TEST_CHROME` at a Chromium binary if
patchright's own is not installed.
