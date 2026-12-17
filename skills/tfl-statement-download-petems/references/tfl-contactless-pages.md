# TfL Contactless and Oyster account: pages the CLI depends on

Observed on the live site on 2026-12-08, signed in to an account with one
Visa contactless card. Every fact here has a matching check in
`tfl-statement/tfl_statement/contract.py`. When the site changes, update this
file and `contract.py` together.

Card digits, ids and amounts below are placeholders.

## Hosts and sign-in

| Host | What it is |
| ---- | ---------- |
| `contactless.tfl.gov.uk` | The account site (ASP.NET MVC, jQuery) |
| `account.tfl.gov.uk` | Azure AD B2C sign-in (`/<tenant>/oauth2/v2.0/authorize?p=b2c_1a_signin&...`) |
| `oyster.tfl.gov.uk` | Oyster cards. Not used by this skill |

- Signed out, any account page (for example `/Dashboard` or the Billing page)
  302s to the B2C authorize URL. The CLI treats any page on
  `account.tfl.gov.uk` as the sign-in barrier, after giving an SSO bounce up
  to 10 seconds to come back.
- After sign-in, B2C form-posts to `contactless.tfl.gov.uk/signin-oidc` and
  lands on the page that was asked for.
- **The site's sign-in cookies have no expiry.** Chromium drops them on exit,
  so a fresh process was signed out straight after a successful login. The CLI
  sets `keep_session_cookies=True`, which carries no-expiry cookies across runs
  in `~/.tfl-statement/session-cookies.json` (mode 0600). With that, a second
  process stayed signed in. `login` checks the file was written by its own
  browser close (`session_not_saved` otherwise), because the shared package
  only logs a failed save.
- **The session still expires.** About 40 minutes after the last successful
  run, the profile redirected to sign-in again. B2C's own cookies did not
  sign it back in silently.
- Signed-in marker: every signed-in page has
  `<form action="/HomePage/SignOut" method="post">`. The signed-out home page
  has only a "Sign in" button.
- The first Billing load after a fresh login once failed with
  `net::ERR_ABORTED` (something navigated the page mid-load), and every
  retry of the same command worked. The CLI retries an aborted navigation
  once by itself; a second abort is reported as `navigation_failed`.
- The Billing page's card select is a second signal: signed out, the page
  redirects to B2C, so it only renders for a session. `login` accepts either
  signal, and starts on the Billing page so it can see the select. A normal
  run that finds the card select without the sign-out form exits 5 with
  `signed_in_marker_missing` (and diagnostics), rather than asking for a
  login that could never satisfy the old marker.

## Billing page (payment history)

```text
GET /NewStatements/Billing
GET /NewStatements/Billing?CardDisplayId=<id>&Period=<M|YYYY>
```

With no parameters it opens the first card on "Last 7 days only". The page
holds a GET form with two selects:

- `select#CardDisplayId`: one option per contactless card.
  `value` is 32 lowercase hex characters, `text` is `ending in 4321`.
  **The id is per sign-in session**: the same card had a different id in the
  DevTools browser and in the CLI's profile. So the CLI never prints it or
  takes it as input; `--card` is the last four digits.
- `select#Period`: `7` = "Last 7 days only", then `M|YYYY` options newest
  first. Only `7` is skipped; any other value that is not `M|YYYY` is a site
  change. The first is labelled "This month" (the current, unfinished month),
  the rest `November 2026` and so on, back about 12 months (13 months
  observed, December 2025 to December 2026). The CLI checks every label
  matches its value. It treats a month as unfinished if it is labelled
  "This month" or is not yet over in London, so a relabelled current month
  is never taken as complete by `--latest`.

The selected options carry `selected`; the CLI checks they match the card and
month it asked for.

### Day rows

One `.statements-list` per day with a charge, newest first:

```html
<div class="statements-list clearfix" data-pageobject="travelstatement-paymentsummary">
  <button class="list-group-item journey-date-heading ...">
    <span class="date-link">27/11/2026</span>
    <span class="pull-right travelstatement-billingdetail-priceheading">£2.20</span>
  </button>
  <div class="list-group collapse in">
    <a class="list-group-item journey-tile" href="/NewStatements/RedirectToJourneyOrRefund?...">
      ... <span data-pageobject="journey-from">Station A</span> to
      <span data-pageobject="journey-to">Station B</span>
      <span class="journey-time">20:22 - 21:04</span>
      <span class="journey-fare">£2.20</span>
    </a>
  </div>
</div>
```

- The CLI reads only the date (`dd/mm/yyyy`) and the day total (`£N.NN`). It
  never reads journeys, so stations and times stay out of its output.
- A month with no charges shows "No payment history exists for this card
  within the selected period." and has no download section.

### Download section

```html
<h2>Download statement</h2>
<p>Visa - 4321 - November 2026 (Payments)</p>
<a href="#" id="travelstatement-pdf-button">Download PDF format</a>
<a href="/NewStatements/DownloadBillingCsv?Period=11%7C2026&CardDisplayId=<id>"
   id="travelstatement-csv-container">Download CSV format</a>
```

The `<p>` is the download name. The CLI checks it names the requested card's
last four digits and the requested month.

## CSV statement

```text
GET /NewStatements/DownloadBillingCsv?Period=11%7C2026&CardDisplayId=<id>
200 text/csv
Content-Disposition: attachment; filename="Visa - 4321 - November 2026 (Payments).csv"
```

```text
Date,Daily Charge (GBP)
09/11/2026,-15.50
13/11/2026,-15.50
27/11/2026,-2.20
```

- Oldest first, CRLF line endings, charges negative. The CLI fetches it in
  the page (same origin, `redirect: 'manual'`, so a sign-in bounce shows as
  status 0) and checks the page's days and amounts match it exactly, as a
  multiset. Disagreement is `statement_mismatch` (exit 5).
- How a refund appears is not yet observed. The page shows amounts without
  a sign, so it cannot tell a refund from a charge, and a positive CSV value
  could equally mean TfL flipped its sign convention. Either way a guess
  could put a wrong total in the filename, so the CLI refuses any positive
  CSV amount with `csv_credit_unverified` (exit 5) and saves nothing. The
  page and CSV are compared with signs. When a refund month is seen live,
  record its page and CSV here and add support.

## PDF statement

There is no server-side PDF. The page carries the statement in an inline
script:

```js
tfl.csc.statements.withPdfBuilder(new tfl.csc.StatementPdfBuilder()
    .withTitle("Payment Statement")
    .withDate("08 December 2026")
    .withCustomerNameAndAddress("<name>", ["<address lines>"])
    .withDateRange("01/11/2026", "30/11/2026")
    .withCardReferenceNumber("<reference>")
    .withCardName("Visa - 4321")
    .withRailcardFeatureEnabled(false)
    .withDownloadName("Visa - 4321 - November 2026 (Payments)"));
```

On click, `#travelstatement-pdf-button` reads the day rows from the DOM, and
jsPDF 1.2.60 builds the document. FileSaver then saves it through a blob URL
with `download="Visa - 4321 - November 2026 (Payments).pdf"`. The CLI clicks
the button and takes Patchright's download event, checks the suggested
filename, reads at most the 20 MB cap and deletes the browser's temporary
copy.

Two live traps (2026-12-08):

- **The handler is bound late**, in jQuery's `document.ready`, behind the
  page's ad and analytics scripts. The CLI waits (up to 15 seconds) for the
  page's `load` event, and clicks again once if no download starts within
  10 seconds.
- **The Cookiebot banner ("Your cookie settings") covers the button** on a
  profile that has not answered it. A pointer click waits for the button to
  be clickable until it times out, which showed up as `no_download` on three
  runs out of three. The CLI dispatches the click event on the button
  instead, which fires the jQuery handler and makes no cookie choice for the
  user.

What the CLI checks in the PDF (jsPDF writes text uncompressed, one
`(string) Tj` per line, so this works without poppler):

- a readable document: a `/Type /Catalog`, a `/Type /Pages` tree, a final
  `%%EOF`, and at least one `/Type /Page` whose `/Contents` names a `stream`
  object (jsPDF writes `/Contents 4 0 R`). Every check below reads only the
  text in those page streams, so text drawn outside a page does not count
- the title `Payment Statement`
- the card name `Visa - 4321` (the scheme name must be letters and spaces)
- the full date range, `01/11/2026 to 30/11/2026`, with the calendar month
  end. For the unfinished current month only the start is checked, because
  TfL's end date for a partial month has not been observed
- each day's total: the date string followed immediately by its `£` amount
  (the order jsPDF draws a day heading in), compared with the page's days as
  a multiset. Swapped totals, or a total that only appears as a journey fare,
  fail

A month with 7 charged days was 20,621 bytes over 2 pages. The CLI refuses
anything under 4,000 bytes. The PDF shows the card holder's name, postal
address and the card reference number, so diagnostics never include a
screenshot.

## Not used

- `/NewStatements/Journey?...`: journey history (taps, including uncharged
  ones). Expenses need charges, so the skill uses the Billing (payments) view.
- Oyster history, refunds, and service-delay claims.
