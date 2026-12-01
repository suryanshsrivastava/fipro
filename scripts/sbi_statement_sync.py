#!/usr/bin/env python3
"""Download the missing SBI statement and feed it into the fipro corpus.

SBI's login (the old retail URL now redirects to YONO, yonoretail.sbi.bank.in) has a captcha, so the script
only fills the username and password from Bitwarden; you solve the captcha, click Login and enter the OTP
yourself, then press Enter in the terminal. From the home page onwards the download is scripted: Transactions,
the account's Statements tab, Custom Date Range, Excel, Download. SBI allows 5 downloads per account per day.

The statement arrives password-protected; it is checked by decrypting and parsing it with fipro and the SBI
password saved in corpus/state/statement_passwords.json. A failed run leaves the browser window open (see
_bank_sync_common.dedicated_window).

Verified live on 2026-12-01: the download phase end to end; the login fill only against the page's structure.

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
)

BANK_DIR = REPO_ROOT / "data" / "sbi"
DEFAULT_BW_ITEM_ID = os.environ.get("BW_SBI_ITEM_ID", "")
LOGIN_URL = "https://yonoretail.sbi.bank.in/registration/welcome"

LOGIN_SCRIPT = (
    SWITCH_TO_WINDOW
    + r'''
import os, time, json
goto_url("'''
    + LOGIN_URL
    + r"""")
wait_for_load()
# The old login URL redirects to YONO (yonoretail.sbi.bank.in), an Angular app that renders the form late.
user_sel, pw_sel = "input[aria-label=UserName]", "input[type=password]"
for _ in range(20):
    if js("!!document.querySelector(" + json.dumps(user_sel) + ")"):
        break
    time.sleep(1)
def fill(sel, value):
    if not js("!!document.querySelector(" + json.dumps(sel) + ")"):
        return False
    fill_input(sel, value)
    return js("document.querySelector(" + json.dumps(sel) + ").value.length") == len(value)
user = fill(user_sel, os.environ["SBI_USERNAME"])
pw = fill(pw_sel, os.environ["SBI_PASSWORD"])
print("FILLED", user, pw)
if not (user and pw):
    print("UNEXPECTED_STATE"); print(page_info()["url"]); print((js("document.body.innerText") or "")[:1500])
"""
)

DOWNLOAD_SCRIPT = (
    SWITCH_TO_WINDOW
    + r"""
import json, os, time
from_date, to_date = "__FROM__", "__TO__"   # DD/MM/YYYY; the YONO datepicker reads day-first
download_dir = os.environ["SBI_DOWNLOAD_DIR"]
def fail(msg):
    print("STEP_FAILED:", msg); print("url:", page_info()["url"])
    print("text:", (js("document.body.innerText") or "")[:1200]); raise SystemExit(1)
def wait_for(expr, what, seconds=20):
    for _ in range(seconds):
        if js(expr):
            return
        time.sleep(1)
    fail("timed out waiting for " + what)
def click_text(selector, text):
    return js("(()=>{const e=Array.from(document.querySelectorAll(" + json.dumps(selector) + ")).find(e=>e.offsetParent&&(e.innerText||'').trim()===" + json.dumps(text) + ");if(!e)return false;e.click();return true;})()")
def field(label):  # the mat-form-field whose label reads `label`
    return "Array.from(document.querySelectorAll('mat-form-field')).find(f=>f.offsetParent&&(f.querySelector('mat-label,label')?.innerText||'').trim()===" + json.dumps(label) + ")"
def choose(label, option):
    js("(" + field(label) + ").querySelector('mat-select').click()"); time.sleep(1.5)
    if not click_text("mat-option", option):
        fail("no %r option under %s" % (option, label))
    time.sleep(1)
    got = js("(" + field(label) + ").querySelector('mat-select').innerText.trim()")
    if got != option:
        fail("%s shows %r, expected %r" % (label, got, option))
def set_date(label, value):
    # The To field fills itself with today's date once From is set, so clear before typing.
    sel = "(" + field(label) + ").querySelector('input')"
    js("(()=>{const e=" + sel + ";e.focus();Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,'');e.dispatchEvent(new Event('input',{bubbles:true}));})()")
    type_text(value); time.sleep(0.5)
    js("(" + sel + ").dispatchEvent(new Event('blur'))"); time.sleep(1)
    got = js("(" + sel + ").value")
    if got != value:
        fail("%s shows %r, expected %r" % (label, got, value))

# Home page -> Transactions -> the savings account's Statements tab.
if "/manageRelationship/transactionAccounts" not in page_info()["url"]:
    wait_for("Array.from(document.querySelectorAll('a')).some(e=>e.offsetParent&&e.innerText.trim()==='Transactions')", "the home page")
    click_text("a", "Transactions")
wait_for("Array.from(document.querySelectorAll('button')).some(e=>e.offsetParent&&e.innerText.trim()==='Statements')", "the account page")
click_text("button", "Statements")
wait_for(field("Duration"), "the statement form")

choose("Duration", "Custom Date Range")
wait_for(field("From"), "the date fields")
set_date("From", from_date)
set_date("To", to_date)
choose("Format", "Excel")
errors = js("Array.from(document.querySelectorAll('mat-error')).filter(e=>e.offsetParent).map(e=>e.innerText.trim()).join(' | ')")
if errors:
    fail("form errors: " + errors)

# The statement arrives as a browser download; send it to the staging dir, then restore the browser default.
cdp("Browser.setDownloadBehavior", behavior="allow", downloadPath=download_dir)
try:
    click_text("button", "Download")
    for _ in range(60):
        time.sleep(1)
        if [f for f in os.listdir(download_dir) if not f.endswith(".crdownload")]:
            print("DOWNLOADED", os.listdir(download_dir)); break
        if "Download Failed" in (js("document.body.innerText") or ""):
            fail("SBI answered Download Failed (often an expired session; log in again and rerun)")
    else:
        fail("no file arrived within 60s")
finally:
    cdp("Browser.setDownloadBehavior", behavior="default")
"""
)


def validate_with_fipro(path: Path, from_date: date, to_date: date) -> None:
    """SBI statements are password-protected, so check the file the way the pipeline will read it:
    decrypt with the saved SBI password, parse it, and require every row inside the requested range."""
    sys.path.insert(0, str(REPO_ROOT))
    from src.config import load_config
    from src.core.parser_registry import ParserRegistry
    from src.core.statement_passwords import load_statement_passwords

    passwords = load_statement_passwords(
        str(REPO_ROOT / load_config(str(REPO_ROOT / "config/config.toml"))["paths"]["statement_passwords"])
    )
    statement = ParserRegistry().extract_transactions(
        str(path), bank_hint="SBI", passwords=passwords, route_name=f"sbi/{path.name}"
    )
    dates = [t.transaction_date for t in statement.transactions]
    if dates and not (from_date <= min(dates) and max(dates) <= to_date):
        raise SystemExit(f"{path} holds {min(dates)} to {max(dates)}, outside the requested {from_date} to {to_date}.")
    print(
        f"Validated {path.name}: {len(dates)} SBI transactions" + (f", {min(dates)} to {max(dates)}." if dates else ".")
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
        staging = BANK_DIR / "current"
        staging.mkdir(exist_ok=True)
        run_phase("download", script, env_extra={"SBI_DOWNLOAD_DIR": str(staging.resolve()), **window_env})

        new_file = find_new_statement(since, BANK_DIR)
        validate_with_fipro(new_file, from_date, to_date)
        dest = file_into_corpus(new_file, BANK_DIR, "sbi", from_date, to_date)
        cleanup_staging(BANK_DIR)
        print(f"Filed statement as {dest} (read-only).")

    if not args.skip_process:
        run(["uv", "run", "fipro", "process"], cwd=REPO_ROOT)
        run(["uv", "run", "fipro", "latest"], cwd=REPO_ROOT)


if __name__ == "__main__":
    main()
