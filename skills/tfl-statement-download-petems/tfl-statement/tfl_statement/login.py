"""``tfl-statement login``: a headed, human-driven sign-in on the dedicated profile.

The waiting, polling and narration are skill_browser's. What is TfL-specific
is the acceptance check: a page on contactless.tfl.gov.uk carrying the
sign-out form, which only signed-in pages have, or the Billing page's card
list, which TfL only renders for a session. Sign-in itself happens on
TfL's Azure AD B2C pages at account.tfl.gov.uk.
"""

from __future__ import annotations

from typing import Any

from skill_browser.login import host_of, human_login

from tfl_statement import contract
from tfl_statement.site import TflAccount


async def interactive_login(
    browser: Any, account: TflAccount, *, timeout_seconds: float
) -> dict[str, Any]:
    already = await human_login(
        browser,
        tool=contract.TOOL_NAME,
        # The Billing page, not the Dashboard: B2C returns to it, and its card
        # list is a second sign-in signal if the sign-out form ever changes.
        start_url=account.site.base_url + contract.billing_path(),
        check=account.is_signed_in,
        timeout_seconds=timeout_seconds,
        goto=account.goto,
        on_sign_in_form=lambda url: host_of(url) == account.site.auth_host,
    )
    # Prove the state normal runs depend on: the Billing page loads signed in
    # and lists at least the card select.
    billing = await account.open_billing()
    return {
        "signed_in": True,
        "already_signed_in": already,
        "cards": len(billing.cards),
    }
