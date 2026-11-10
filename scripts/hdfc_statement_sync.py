#!/usr/bin/env python3
"""Download the missing HDFC NetBanking statement and feed it into the fipro corpus.

The only manual step is entering the OTP HDFC texts you, directly into the bank's own
page. Everything else (reading the gap from `fipro latest`, logging in, selecting the
account/period/format, downloading, validating, filing the statement read-only, and
running `fipro process`) is scripted.

Usage:
    uv run python scripts/hdfc_statement_sync.py
    uv run python scripts/hdfc_statement_sync.py --from 2026-10-01 --to 2026-11-07

Requirements:
  - Brave/Chromium already running with --remote-debugging-port=9222 (or set BU_CDP_WS
    to a specific `ws://.../devtools/browser/<id>` endpoint).
  - `browser-harness` installed (see the browser-harness skill) and on PATH.
  - `bw` (Bitwarden CLI) configured for your account (`bw config server ...`, `bw login`).
  - BW_HDFC_ITEM_ID set to your saved HDFC login's Bitwarden item id (or a unique search
    term bw can resolve, e.g. "hdfc"), or pass --item-id.

This script never prints your password or OTP, and never types the OTP for you. See
scripts/_bank_sync_common.py for exactly how credentials and the browser window are
handled (shared with the other bank-sync scripts).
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

BANK_DIR = REPO_ROOT / "data" / "hdfc"
DEFAULT_BW_ITEM_ID = os.environ.get("BW_HDFC_ITEM_ID", "")

LOGIN_SCRIPT = (
    SWITCH_TO_WINDOW
    + r"""
# Login with vault-free credentials passed via env (never argv, never printed)
import os, time, json
def wait_form():
    # HDFC redirects while loading, which aborts an in-flight evaluate; retry until the form is stable.
    for _ in range(8):
        try:
            if js("(async()=>{for(let i=0;i<100;i++){if(document.querySelector('#username'))return true;"
                  "await new Promise(r=>setTimeout(r,100));}return false;})()"):
                return
        except RuntimeError as e:
            if "navigated" not in str(e): raise
        time.sleep(1.5)
    raise RuntimeError("login form did not load")
def click_login():
    try: js("document.querySelector('#kc-login').click()")
    except RuntimeError as e:
        if "navigated" not in str(e): raise  # the click itself navigated; that is the expected outcome
def set_field(selector, value):
    # Native setter + events, so the page's own validation sees the value like typed input.
    js("(()=>{const el=document.querySelector(" + json.dumps(selector) + ");el.focus();"
       "Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el," + json.dumps(value) + ");"
       "for(const t of ['input','change','blur'])el.dispatchEvent(new Event(t,{bubbles:true}));})()")
username = os.environ["HDFC_USERNAME"]
password = os.environ["HDFC_PASSWORD"]
goto_url("https://now.hdfc.bank.in/retail-app/")
wait_for_load()
wait_form()
set_field("#username", username)
set_field("#password", password)
time.sleep(0.4)
click_login()
time.sleep(2)
body = js("document.body.innerText") or ""
if "Session timed out" in body:
    goto_url("https://now.hdfc.bank.in/retail-app/")
    wait_for_load()
    wait_form()
    set_field("#username", username)
    set_field("#password", password)
    time.sleep(0.4)
    click_login()
    time.sleep(2)
def wait_after_login():
    # The OTP prompt or dashboard appears after a few redirects; wait for either instead of judging at 2s.
    for _ in range(40):
        try:
            if js("!!document.querySelector('#channel-SMS')") or "/dashboard" in page_info()["url"]:
                return
        except RuntimeError as e:
            if "navigated" not in str(e): raise
        time.sleep(1)
wait_after_login()
has_otp = False
try: has_otp = js("!!document.querySelector('#channel-SMS')")
except RuntimeError as e:
    if "navigated" not in str(e): raise
if has_otp:
    js("document.querySelector('#channel-SMS').click();"
       "document.querySelector('#mfa-get-otp-btn').click()")
    print("OTP_REQUESTED")
elif "/dashboard" in page_info()["url"]:
    print("ALREADY_LOGGED_IN")
else:
    print("UNEXPECTED_STATE")
    print(js("document.body.innerText")[:1500])
"""
)

WAIT_FOR_DASHBOARD_SCRIPT = (
    SWITCH_TO_WINDOW
    + r"""
import time
deadline = time.time() + 180
while time.time() < deadline:
    url = page_info()["url"]
    if "/dashboard" in url:
        print("LOGGED_IN")
        break
    time.sleep(2)
else:
    print("TIMED_OUT")
    print(js("document.body.innerText")[:1500])
"""
)

DOWNLOAD_SCRIPT = (
    SWITCH_TO_WINDOW
    + r"""
import json, time
from_date, to_date = "__FROM__", "__TO__"   # MM/DD/YYYY: the form reads them month-first

def fail(msg):
    print("STEP_FAILED:", msg)
    print("url:", page_info()["url"])
    print("text:", (js("document.body.innerText") or "")[:600])
    raise SystemExit(1)

def find_text(pattern):
    r = js("(() => { const re = new RegExp(" + json.dumps(pattern) + ", 'i');"
           "const els = Array.from(document.querySelectorAll('body *')).filter(e => e.offsetParent !== null"
           " && (e.innerText||'').trim().length < 80 && re.test((e.innerText||'').trim()));"
           "const el = els.filter(e => !Array.from(e.children).some(c => els.includes(c)))[0]; if (!el) return null;"
           "el.scrollIntoView({block:'center'});"
           "const b = el.getBoundingClientRect(); return JSON.stringify({x:b.x+b.width/2,y:b.y+b.height/2}); })()")
    return json.loads(r) if r else None

def click_text(pattern, what):
    pt = find_text(pattern)
    if not pt: fail("could not find " + what)
    click_at_xy(pt["x"], pt["y"]); time.sleep(1.5)

def pick_select(option_text):
    js("(()=>{const t=" + json.dumps(option_text) + ";const el=Array.from(document.querySelectorAll('select')).find(s=>Array.from(s.options).some(o=>o.text.trim()===t));"
       "el.selectedIndex=Array.from(el.options).findIndex(o=>o.text.trim()===t);"
       "el.dispatchEvent(new Event('input',{bubbles:true}));el.dispatchEvent(new Event('change',{bubbles:true}));})()")

def set_date(placeholder, value):
    js("(()=>{const el=Array.from(document.querySelectorAll('input')).find(e=>e.placeholder===" + json.dumps(placeholder) + ");el.focus();"
       "Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el," + json.dumps(value) + ");"
       "for(const t of ['input','change','blur'])el.dispatchEvent(new Event(t,{bubbles:true}));})()")

# Open the statement page through the UI: a direct URL load logs NetBanking out.
js("Array.from(document.querySelectorAll('button')).find(e=>e.innerText.includes('Get Statement')).click()")
for _ in range(40):
    try:
        if find_text("^Select an A/c$"): break
    except RuntimeError as e:
        if "navigated" not in str(e) and "timed out" not in str(e): raise
    time.sleep(1)
else:
    fail("statement form did not load")

# Account: the dropdown lists every account on the login; pick the one under your own name.
click_text("^Select an A/c$", "the account dropdown")
click_text("^SURYANSH SRIVASTAVA$", "your account in the list")
time.sleep(1.5)
if "SURYANSH" not in (js("(document.body.innerText.match(/Account selected:[^\\n]*/)||[''])[0]") or ""):
    fail("wrong account selected")

pick_select("Custom Date"); time.sleep(1.5)
set_date("From Date", from_date); set_date("To Date", to_date); time.sleep(1.5)
pick_select("Excel"); time.sleep(1)
shown = js("Array.from(document.querySelectorAll('input')).filter(e=>/Date/.test(e.placeholder)).map(e=>e.value).join(';')")
print("DATES_SHOWN:", shown)   # the page shows DD-MM-YYYY
r = js("(()=>{const b=Array.from(document.querySelectorAll('button')).find(e=>e.innerText.trim()==='Download'&&!e.closest('tr'));"
       "if(!b)return null;b.scrollIntoView({block:'center'});const r=b.getBoundingClientRect();return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2})})()")
if not r: fail("no Download button")
pt = json.loads(r); click_at_xy(pt["x"], pt["y"])
# That only queues the statement; it then appears in "Recently Downloaded" and needs its own Download click.
want = "__ROWKEY__"
row_js = ("(()=>{const row=Array.from(document.querySelectorAll('tr')).find(r=>r.innerText.replace(/\\s+/g,' ').startsWith(" + json.dumps(want) + "));"
          "if(!row)return null;const b=Array.from(row.querySelectorAll('button,a')).find(e=>/Download/.test(e.innerText));if(!b)return null;"
          "b.scrollIntoView({block:'center'});const r=b.getBoundingClientRect();return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2})})()")
for _ in range(30):
    r = js(row_js)
    if r: break
    time.sleep(1)
else:
    fail("the requested statement never appeared in Recently Downloaded")
pt = json.loads(r); click_at_xy(pt["x"], pt["y"])
time.sleep(5)
print("DOWNLOAD_CLICKED")
"""
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from", dest="from_date", help="YYYY-MM-DD (default: from fipro latest)")
    parser.add_argument("--to", dest="to_date", help="YYYY-MM-DD (default: from fipro latest)")
    parser.add_argument(
        "--item-id", default=DEFAULT_BW_ITEM_ID, help="Bitwarden item id for the HDFC login (default: $BW_HDFC_ITEM_ID)"
    )
    parser.add_argument(
        "--skip-process", action="store_true", help="File the statement but don't run `fipro process` afterwards"
    )
    args = parser.parse_args()

    if not args.item_id:
        raise SystemExit("Pass --item-id or set BW_HDFC_ITEM_ID to your Bitwarden login's item id.")

    from_date, to_date = needed_range("HDFC", args.from_date, args.to_date)
    to_date = min(to_date, date.today() - timedelta(days=1))  # the form rejects today's date
    if from_date > to_date:
        print(f"HDFC is already caught up through {to_date}. Nothing to download.")
        return
    print(f"Downloading HDFC statement for {from_date} to {to_date}.")

    with dedicated_window() as window_env:
        session = bw_unlocked_session()
        username = bw_field(args.item_id, "username", session)
        password = bw_field(args.item_id, "password", session)
        try:
            login_out = run_phase(
                "login",
                LOGIN_SCRIPT,
                env_extra={
                    "HDFC_USERNAME": username,
                    "HDFC_PASSWORD": password,
                    **window_env,
                },
            )
        finally:
            del password

        if "ALREADY_LOGGED_IN" in login_out:
            pass
        elif "OTP_REQUESTED" in login_out:
            input(
                "\nHDFC sent you an OTP. Enter it directly into the browser page now, "
                "then press Enter here to continue..."
            )
            dash_out = run_phase("wait-for-dashboard", WAIT_FOR_DASHBOARD_SCRIPT, env_extra=window_env, timeout=200)
            if "LOGGED_IN" not in dash_out:
                raise SystemExit("Login did not reach the dashboard after the OTP step. Check the browser and re-run.")
        else:
            raise SystemExit(f"Unexpected login state:\n{login_out}")

        since = time.time()
        download_script = (
            DOWNLOAD_SCRIPT.replace("__FROM__", from_date.strftime("%m/%d/%Y"))
            .replace("__TO__", to_date.strftime("%m/%d/%Y"))
            .replace("__ROWKEY__", f"{from_date:%d %b %Y} - {to_date:%d %b %Y}")
        )
        run_phase("download", download_script, env_extra=window_env)

        new_file = find_new_statement(since, BANK_DIR)
        validate_statement_header(new_file)
        dest = file_into_corpus(new_file, BANK_DIR, "hdfc", from_date, to_date)
        cleanup_staging(BANK_DIR)
        print(f"Filed statement as {dest} (read-only).")

    if not args.skip_process:
        run(["uv", "run", "fipro", "process"], cwd=REPO_ROOT)
        run(["uv", "run", "fipro", "latest"], cwd=REPO_ROOT)


if __name__ == "__main__":
    main()
