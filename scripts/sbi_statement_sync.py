#!/usr/bin/env python3
"""Download the missing SBI statement and feed it into the fipro corpus.

SBI's NetBanking login has a captcha, so unlike HDFC the script only fills the username and password from
Bitwarden; you solve the captcha, click Login and enter the OTP yourself, then press Enter in the terminal.
From the logged-in page onwards the download is scripted.

*** STATUS: UNVERIFIED. No SBI page has been seen live. The login selectors try common ids and fall back to
printing what is on the page; the download phase prints the statement page and stops until its selectors are
filled in from a live run. A failed run leaves the browser window open (see _bank_sync_common.dedicated_window). ***

Usage:
    uv run python scripts/sbi_statement_sync.py --item-id <bitwarden item id>
    uv run python scripts/sbi_statement_sync.py --from 2026-10-05 --to 2026-11-20
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, timedelta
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

BANK_DIR = REPO_ROOT / "data" / "sbi"
DEFAULT_BW_ITEM_ID = os.environ.get("BW_SBI_ITEM_ID", "")
LOGIN_URL = "https://retail.onlinesbi.sbi/retail/login.htm"

LOGIN_SCRIPT = (
    SWITCH_TO_WINDOW
    + r'''
import os, time, json
goto_url("'''
    + LOGIN_URL
    + r"""")
wait_for_load(); time.sleep(2)
# "Continue to Login" style landing pages: click through if present.
js("(()=>{const b=Array.from(document.querySelectorAll('a,button')).find(e=>/continue to login|^login$/i.test((e.innerText||'').trim()));if(b)b.click();})()")
time.sleep(2)
def fill(selectors, value):
    for sel in selectors:
        if js("!!document.querySelector(" + json.dumps(sel) + ")"):
            fill_input(sel, value); return sel
    return None
user = fill(["#username", "input[name=userName]", "input[name=username]", "input[type=text]"], os.environ["SBI_USERNAME"])
pw = fill(["#label2", "input[name=password]", "input[type=password]"], os.environ["SBI_PASSWORD"])
print("FILLED", bool(user), bool(pw))
if not (user and pw):
    print("UNEXPECTED_STATE"); print(page_info()["url"]); print((js("document.body.innerText") or "")[:1500])
"""
)

DOWNLOAD_SCRIPT = (
    SWITCH_TO_WINDOW
    + r"""
import json, time
from_date, to_date = "__FROM__", "__TO__"   # DD/MM/YYYY
def fail(msg):
    print("STEP_FAILED:", msg); print("url:", page_info()["url"])
    print("visible:", js("Array.from(document.querySelectorAll('a,button,input,select')).filter(e=>e.offsetParent).map(e=>(e.id||e.tagName)+':'+((e.innerText||e.value||e.name||'')+'').trim().slice(0,30)).slice(0,60).join(' | ')"))
    print("text:", (js("document.body.innerText") or "")[:800]); raise SystemExit(1)
# Placeholder: find the account-statement entry point from the logged-in page.
clicked = js("(()=>{const e=Array.from(document.querySelectorAll('a,button,span,div')).filter(e=>e.offsetParent&&/account statement|e-statement|statement/i.test((e.innerText||'').trim())&&(e.innerText||'').trim().length<40)[0];if(!e)return false;e.click();return true;})()")
time.sleep(4)
fail("SBI statement page selectors are not written yet (clicked a statement link: %s); read this dump" % clicked)
"""
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from", dest="from_date", help="YYYY-MM-DD (default: from fipro latest)")
    parser.add_argument("--to", dest="to_date", help="YYYY-MM-DD (default: from fipro latest)")
    parser.add_argument("--item-id", default=DEFAULT_BW_ITEM_ID, help="Bitwarden item id (default: $BW_SBI_ITEM_ID)")
    parser.add_argument("--skip-process", action="store_true")
    args = parser.parse_args()
    if not args.item_id:
        raise SystemExit("Pass --item-id or set BW_SBI_ITEM_ID to your SBI Bitwarden login's item id.")

    from_date, to_date = needed_range("SBI", args.from_date, args.to_date)
    to_date = min(to_date, date.today() - timedelta(days=1))
    if from_date > to_date:
        print(f"SBI is already caught up through {to_date}. Nothing to download.")
        return
    print(f"Downloading SBI statement for {from_date} to {to_date}.")

    with dedicated_window() as window_env:
        session = bw_unlocked_session()
        username = bw_field(args.item_id, "username", session)
        password = bw_field(args.item_id, "password", session)
        try:
            out = run_phase(
                "login", LOGIN_SCRIPT, env_extra={"SBI_USERNAME": username, "SBI_PASSWORD": password, **window_env}
            )
        finally:
            del password
        if "UNEXPECTED_STATE" in out:
            raise SystemExit("Could not find the SBI login fields; see the page dump above.")
        input(
            "\nSolve the captcha, log in and enter the OTP in the browser, wait for the home page, then press Enter here..."
        )

        since = time.time()
        script = DOWNLOAD_SCRIPT.replace("__FROM__", from_date.strftime("%d/%m/%Y")).replace(
            "__TO__", to_date.strftime("%d/%m/%Y")
        )
        run_phase("download", script, env_extra=window_env)

        new_file = find_new_statement(since, BANK_DIR)
        validate_statement_header(new_file)
        dest = file_into_corpus(new_file, BANK_DIR, "sbi", from_date, to_date)
        cleanup_staging(BANK_DIR)
        print(f"Filed statement as {dest} (read-only).")

    if not args.skip_process:
        run(["uv", "run", "fipro", "process"], cwd=REPO_ROOT)
        run(["uv", "run", "fipro", "latest"], cwd=REPO_ROOT)


if __name__ == "__main__":
    main()
