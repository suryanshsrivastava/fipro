#!/usr/bin/env python3
"""Download the missing Axis Bank statement and feed it into the fipro corpus.

Same contract as hdfc_statement_sync.py: the only manual step is entering the OTP Axis
texts you, directly into the bank's own page. Everything else (reading the gap from
`fipro latest`, logging in, selecting the account/period/format, downloading, validating,
filing the statement read-only, and running `fipro process`) is scripted.

Usage:
    uv run python scripts/axis_statement_sync.py
    uv run python scripts/axis_statement_sync.py --from 2026-10-18 --to 2026-11-08

Requirements: same as hdfc_statement_sync.py (Chromium with CDP debugging reachable,
browser-harness on PATH, bw CLI configured) plus BW_AXIS_ITEM_ID set to your saved Axis
NetBanking login's Bitwarden item id or a unique search term, or pass --item-id.

*** STATUS: login phase is verified against the live Axis NetBanking login page
(https://omni.axis.bank.in/axisretailbanking/) — the field ids (#custid, #pass,
#APLOGIN) and the fact that the password field needs real keystrokes (fill_input, not a
raw JS .value assignment — it's bound to an Angular reactive form with a custom virtual
keyboard directive) were all confirmed live. The OTP and statement-download phases below
are UNVERIFIED PLACEHOLDERS: Axis's post-login screens were never reached live (no
credential was available to log in with), so those selectors are guesses modeled on
HDFC's flow, not confirmed against the real site. Expect to fix them after the first
live run reaches the OTP screen — read whatever `UNEXPECTED_STATE` prints and adjust
the selectors below the same way the HDFC script's were learned. ***
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bank_sync_common import (  # noqa: E402
    REPO_ROOT,
    SWITCH_TO_WINDOW,
    bw_field,
    bw_unlocked_session,
    cleanup_staging,
    dedicated_window,
    file_into_corpus,
    find_new_statement,
    needed_range,
    run,
    run_phase,
    validate_statement_header,
)

BANK_DIR = REPO_ROOT / "data" / "axis"
DEFAULT_BW_ITEM_ID = os.environ.get("BW_AXIS_ITEM_ID", "")
LOGIN_URL = "https://omni.axis.bank.in/axisretailbanking/"

# -- Verified live (2026-11-08) --------------------------------------------------------
LOGIN_SCRIPT = (
    SWITCH_TO_WINDOW
    + r'''
import os, time
username = os.environ["AXIS_USERNAME"]
password = os.environ["AXIS_PASSWORD"]
goto_url("'''
    + LOGIN_URL
    + r"""")
wait_for_load()
js("(async()=>{for(let i=0;i<100;i++){if(document.querySelector('#custid'))return true;"
   "await new Promise(r=>setTimeout(r,100));}throw new Error('login form did not load');})()")
# The password field (#pass) is bound to an Angular reactive form with a custom virtual
# keyboard directive (mrwkeyboard) — fill_input's real keystrokes work, a raw JS .value
# assignment does not reliably update the form's internal state.
fill_input("#custid", username)
fill_input("#pass", password)
js("document.querySelector('#APLOGIN').click()")
time.sleep(3)
body = js("document.body.innerText") or ""
url = page_info()["url"]
# UNVERIFIED: guessing Axis shows an OTP step somewhere in its post-login flow, the same
# shape as HDFC's. Adjust the detection below once a live run shows the real page.
has_otp = js("!!document.querySelector('input[autocomplete=one-time-code], "
             "input[name*=otp i], input[name*=code i]')")
if has_otp:
    print("OTP_REQUESTED")
elif "dashboard" in url.lower() or "home" in url.lower():
    print("ALREADY_LOGGED_IN")
else:
    print("UNEXPECTED_STATE")
    print(url)
    print(body[:2000])
"""
)

# -- UNVERIFIED PLACEHOLDER: fix after the first live run reaches this screen ----------
WAIT_FOR_DASHBOARD_SCRIPT = (
    SWITCH_TO_WINDOW
    + r"""
import time
deadline = time.time() + 180
while time.time() < deadline:
    url = page_info()["url"].lower()
    if "dashboard" in url or "home" in url:
        print("LOGGED_IN")
        break
    time.sleep(2)
else:
    print("TIMED_OUT")
    print(page_info()["url"])
    print(js("document.body.innerText")[:1500])
"""
)

# -- UNVERIFIED PLACEHOLDER: fix after the first live run reaches this screen ----------
# Modeled on HDFC's flow (find a "Statement"/"Download Statement" link, pick the
# account, set a custom date range, pick Excel, click Download) but none of these
# selectors have been confirmed against the real Axis statement-download page.
DOWNLOAD_SCRIPT = (
    SWITCH_TO_WINDOW
    + r"""
import json, time
from_date, to_date = "__FROM__", "__TO__"
js("(() => {"
   "  const el = Array.from(document.querySelectorAll('a,button')).find("
   "    e => /statement/i.test(e.innerText||''));"
   "  if (!el) throw new Error('no Statement link/button found \u2014 fix this selector');"
   "  el.click();"
   "})()")
wait_for_load()
print("REACHED_STATEMENT_PAGE_UNVERIFIED")
print(page_info()["url"])
print(js("document.body.innerText")[:2000])
raise SystemExit(
    "axis_statement_sync.py's DOWNLOAD_SCRIPT is a placeholder past this point \u2014 "
    "read the page dump just printed above and fill in the real account/period/format/"
    "download selectors, the same way HDFC's were learned live."
)
"""
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from", dest="from_date", help="YYYY-MM-DD (default: from fipro latest)")
    parser.add_argument("--to", dest="to_date", help="YYYY-MM-DD (default: from fipro latest)")
    parser.add_argument(
        "--item-id",
        default=DEFAULT_BW_ITEM_ID,
        help="Bitwarden item id/search term for the Axis login (default: $BW_AXIS_ITEM_ID)",
    )
    parser.add_argument(
        "--skip-process", action="store_true", help="File the statement but don't run `fipro process` afterwards"
    )
    args = parser.parse_args()

    if not args.item_id:
        raise SystemExit(
            "Pass --item-id or set BW_AXIS_ITEM_ID to your Bitwarden login's item id "
            '(or a unique search term, e.g. "axis").'
        )

    from_date, to_date = needed_range("AXIS", args.from_date, args.to_date)
    if from_date > to_date:
        print(f"AXIS is already caught up through {to_date}. Nothing to download.")
        return
    print(f"Downloading AXIS statement for {from_date} to {to_date}.")

    with dedicated_window() as window_env:
        session = bw_unlocked_session()
        username = bw_field(args.item_id, "username", session)
        password = bw_field(args.item_id, "password", session)
        try:
            login_out = run_phase(
                "login",
                LOGIN_SCRIPT,
                env_extra={
                    "AXIS_USERNAME": username,
                    "AXIS_PASSWORD": password,
                    **window_env,
                },
            )
        finally:
            del password

        if "ALREADY_LOGGED_IN" in login_out:
            pass
        elif "OTP_REQUESTED" in login_out:
            input(
                "\nAxis sent you an OTP. Enter it directly into the browser page now, "
                "then press Enter here to continue..."
            )
            dash_out = run_phase("wait-for-dashboard", WAIT_FOR_DASHBOARD_SCRIPT, env_extra=window_env, timeout=200)
            if "LOGGED_IN" not in dash_out:
                raise SystemExit("Login did not reach the dashboard after the OTP step. Check the browser and re-run.")
        else:
            raise SystemExit(f"Unexpected login state:\n{login_out}")

        since = time.time()
        download_script = DOWNLOAD_SCRIPT.replace("__FROM__", from_date.strftime("%d/%m/%Y")).replace(
            "__TO__", to_date.strftime("%d/%m/%Y")
        )
        run_phase("download", download_script, env_extra=window_env)

        new_file = find_new_statement(since, BANK_DIR)
        validate_statement_header(new_file)
        dest = file_into_corpus(new_file, BANK_DIR, "axis", from_date, to_date)
        cleanup_staging(BANK_DIR)
        print(f"Filed statement as {dest} (read-only).")

    if not args.skip_process:
        run(["uv", "run", "fipro", "process"], cwd=REPO_ROOT)
        run(["uv", "run", "fipro", "latest"], cwd=REPO_ROOT)


if __name__ == "__main__":
    main()
