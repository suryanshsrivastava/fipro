"""Shared plumbing for per-bank statement-sync scripts (hdfc_statement_sync.py,
axis_statement_sync.py, ...future banks): the fipro gap lookup, Bitwarden CLI credential
fetch, dedicated-window browser automation harness, and corpus filing. Bank-specific
login/OTP/statement-download flows stay in each bank's own script; only the reusable
skeleton lives here.

Credentials come from the `bw` CLI, used either interactively (this script's own `getpass` prompt, run directly by
a human in their own terminal) or via a pre-unlocked session (BW_SESSION env var, or a
session-key file at BW_SESSION_FILE / ~/.config/bw-cli/session the human created
themselves with `bw unlock --raw > that-file`) so a later automated run never needs to
prompt at all. Either way the master password is typed once by a human into `bw`'s own
prompt, never relayed through anything that reads or logs it.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TARGET_FILE_ENV = "BANK_SYNC_TARGET_FILE"
DOWNLOAD_DIR_ENV = "BANK_SYNC_DOWNLOAD_DIR"  # read by name in OPEN_WINDOW_SCRIPT
DEFAULT_BW_SESSION_FILE = Path.home() / ".config" / "bw-cli" / "session"

# Every phase script sources this first: switches to the dedicated window created for
# this run (its target id lives in the file named by BANK_SYNC_TARGET_FILE) instead of
# whatever tab browser-harness would otherwise default to.
SWITCH_TO_WINDOW = (
    r'''
import json, os
import browser_harness.helpers as _h
_target_file = os.environ["'''
    + TARGET_FILE_ENV
    + r""""]
_target_id = json.loads(open(_target_file).read())["target_id"]
_h.switch_tab(_target_id)
"""
)

OPEN_WINDOW_SCRIPT = (
    r'''
# A brand new browser WINDOW (not just a tab) for this run: whatever else is open stays
# untouched, and there is no leftover same-origin tab from a previous run to confuse the
# account/period selectors or the vault's/supervisor's page-matching.
import json, os
import browser_harness.helpers as h
result = cdp("Target.createTarget", url="about:blank", newWindow=True)
target_id = result["targetId"]
h.switch_tab(target_id)
open(os.environ["'''
    + TARGET_FILE_ENV
    + r""""], "w").write(json.dumps({"target_id": target_id}))
# Every download of this run lands in its own folder outside the corpus (browser-wide until restored).
cdp("Browser.setDownloadBehavior", behavior="allow", downloadPath=os.environ["BANK_SYNC_DOWNLOAD_DIR"])
print("WINDOW_OPENED", target_id)
"""
)

RESTORE_DOWNLOADS_SCRIPT = (
    SWITCH_TO_WINDOW
    + r"""
cdp("Browser.setDownloadBehavior", behavior="default")
print("DOWNLOADS_RESTORED")
"""
)

CLOSE_WINDOW_SCRIPT = (
    SWITCH_TO_WINDOW
    + r"""
cdp("Target.closeTarget", targetId=_target_id)
print("WINDOW_CLOSED")
"""
)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, text=True, **kw)


# --------------------------------------------------------------------------- #
# What range do we need? (reuses fipro's own gap detection)
# --------------------------------------------------------------------------- #


def needed_range(bank: str, explicit_from: str | None, explicit_to: str | None) -> tuple[date, date]:
    if explicit_from and explicit_to:
        return date.fromisoformat(explicit_from), date.fromisoformat(explicit_to)
    result = subprocess.run(["uv", "run", "fipro", "latest"], cwd=REPO_ROOT, check=True, text=True, capture_output=True)
    match = re.search(
        rf"^{re.escape(bank)}: .*download (\d{{4}}-\d{{2}}-\d{{2}}) to (\d{{4}}-\d{{2}}-\d{{2}})",
        result.stdout,
        re.MULTILINE,
    )
    if not match:
        raise SystemExit(f"Could not find {bank}'s gap in `fipro latest` output:\n{result.stdout}")
    return date.fromisoformat(match.group(1)), date.fromisoformat(match.group(2))


# --------------------------------------------------------------------------- #
# Credentials: Bitwarden CLI only. They reach the login phase as environment variables of that one
# browser-harness process and are never printed; run_phase turns browser-harness recording off.
# --------------------------------------------------------------------------- #


def bw_unlocked_session(session_file: Path = DEFAULT_BW_SESSION_FILE) -> str:
    """A BW_SESSION token, from (in order): the env var, a session-key file the human
    created themselves (`bw unlock --raw > session_file`), or this process's own
    interactive prompt as a last resort — which only works when a human is actually at
    this terminal, since it blocks on real keyboard input with no echo."""
    session = os.environ.get("BW_SESSION", "")
    if session:
        return session
    if session_file.exists():
        session = session_file.read_text().strip()
        if session:
            return session
    status = json.loads(subprocess.run(["bw", "status"], check=True, text=True, capture_output=True).stdout)
    if status.get("status") == "unlocked":
        # Unlocked via the desktop app / a prior `bw login --sso` flow with no session
        # token needed locally; `bw get` will work without one.
        return ""
    master = getpass.getpass("Bitwarden master password (not shown, not sent anywhere else): ")
    # `bw` does not read the password from a pipe; --passwordenv keeps it out of argv and the process list.
    result = subprocess.run(
        ["bw", "unlock", "--raw", "--passwordenv", "FIPRO_BW_PASSWORD"],
        env={**os.environ, "FIPRO_BW_PASSWORD": master},
        text=True,
        capture_output=True,
    )
    del master
    if result.returncode != 0:
        raise SystemExit(f"bw unlock failed: {result.stderr.strip() or result.stdout.strip() or 'no message'}")
    return result.stdout.strip()


def bw_field(item_search: str, field: str, session: str) -> str:
    """`field` is 'username' or 'password'. `item_search` is a bw item id or a unique
    search term; bw errors with the candidates listed when it's ambiguous."""
    env = {**os.environ, **({"BW_SESSION": session} if session else {})}
    result = subprocess.run(["bw", "get", field, item_search], env=env, text=True, capture_output=True)
    if result.returncode != 0:
        raise SystemExit(
            f"bw get {field} {item_search!r} failed: {result.stderr.strip() or 'no message'}\n"
            "Find the item id with: bw list items --search <name> | jq '.[] | {id, name}' "
            "and pass it as --item-id or the bank's BW_<BANK>_ITEM_ID."
        )
    return result.stdout.strip()


# --------------------------------------------------------------------------- #
# Browser plumbing: find the CDP endpoint, run phases through browser-harness.
# --------------------------------------------------------------------------- #


def cdp_ws_url() -> str:
    url = os.environ.get("BU_CDP_WS")
    if url:
        return url
    # Remote debugging turned on from chrome://inspect serves no /json/version; the browser writes its
    # port and ws path to DevToolsActivePort instead. A file left by a browser that is no longer running is skipped.
    for profile in (".config/BraveSoftware/Brave-Browser", ".config/chromium", ".config/google-chrome"):
        active = Path.home() / profile / "DevToolsActivePort"
        lines = active.read_text().split() if active.exists() else []
        if len(lines) >= 2:
            with suppress(OSError), socket.create_connection(("127.0.0.1", int(lines[0])), timeout=1):
                return f"ws://127.0.0.1:{lines[0]}{lines[1]}"
    try:
        with urllib.request.urlopen("http://127.0.0.1:9222/json/version", timeout=3) as resp:
            info = json.loads(resp.read())
        return info["webSocketDebuggerUrl"]
    except Exception as exc:
        raise SystemExit(
            "Could not reach a local Chromium CDP endpoint on 127.0.0.1:9222.\n"
            "Start your browser with --remote-debugging-port=9222 (consent prompt may "
            "appear once), or set BU_CDP_WS to a known ws://.../devtools/browser/<id> "
            f"endpoint.\n({exc})"
        ) from exc


def run_phase(
    name: str, script: str, *, env_extra: dict[str, str] | None = None, timeout: int = 90, bu_name: str = "bank-sync"
) -> str:
    """Pipe `script` into `browser-harness` and return its stdout."""
    # BH_RECORD=0: recordings screenshot every typed value, and only mask type=password inputs.
    env = {**os.environ, "BU_CDP_WS": cdp_ws_url(), "BU_NAME": bu_name, "BH_RECORD": "0", **(env_extra or {})}
    print(f"-- {name} --", file=sys.stderr)
    result = subprocess.run(["browser-harness"], input=script, env=env, text=True, capture_output=True, timeout=timeout)
    if result.stdout:
        print(result.stdout, file=sys.stderr)
    if result.returncode != 0:
        raise SystemExit(f"{name} failed (exit {result.returncode}):\n{result.stderr[-4000:]}")
    return result.stdout


@contextmanager
def dedicated_window() -> Iterator[dict[str, str]]:
    """Opens a fresh browser window whose downloads go to a new temporary folder outside the corpus,
    and yields the env dict every run_phase() call in the block must receive. Afterwards it restores
    the browser's download behaviour and, on success, closes the window and removes the folder. A
    failure leaves both, so the failing step can be inspected and fixed in place."""
    with tempfile.NamedTemporaryFile(prefix="bank_sync_target_", suffix=".json", delete=False) as tf:
        target_file = Path(tf.name)
    download_dir = Path(tempfile.mkdtemp(prefix="bank_sync_download_"))
    window_env = {TARGET_FILE_ENV: str(target_file), DOWNLOAD_DIR_ENV: str(download_dir)}
    opened = succeeded = False
    try:
        run_phase("open-window", OPEN_WINDOW_SCRIPT, env_extra=window_env)
        opened = True
        yield window_env
        succeeded = True
    finally:
        if opened:  # restore while the window still exists: browser-harness refuses to send from a closed tab
            try:
                run_phase("restore-downloads", RESTORE_DOWNLOADS_SCRIPT, env_extra=window_env, timeout=20)
            except SystemExit as exc:
                print(f"(could not restore the browser's download behaviour: {exc})", file=sys.stderr)
        if succeeded:
            try:
                run_phase("close-window", CLOSE_WINDOW_SCRIPT, env_extra=window_env, timeout=20)
            except SystemExit as exc:
                print(f"(could not close the dedicated window cleanly: {exc})", file=sys.stderr)
            shutil.rmtree(download_dir, ignore_errors=True)
            target_file.unlink(missing_ok=True)
        elif opened:
            print(f"\nStep failed: the browser window is left open; downloads are in {download_dir}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# Find, validate and file the downloaded statement.
# --------------------------------------------------------------------------- #


def find_new_statement(window_env: dict[str, str], *, wait_seconds: int = 60) -> Path:
    """The one finished download in this run's own download folder."""
    download_dir = Path(window_env[DOWNLOAD_DIR_ENV])
    for _ in range(wait_seconds):
        files = list(download_dir.iterdir())
        finished = [f for f in files if not f.name.endswith(".crdownload")]
        if len(finished) > 1:
            raise SystemExit(f"Expected one statement in {download_dir}, found {sorted(f.name for f in finished)}.")
        if finished and len(files) == 1:
            return finished[0]
        time.sleep(1)
    raise SystemExit(f"No finished statement appeared in {download_dir} within {wait_seconds}s.")


def validate_statement_header(path: Path, must_contain: str = "Statement") -> None:
    if path.suffix.lower() == ".xlsx":
        import openpyxl

        sheet = openpyxl.load_workbook(path, read_only=True).worksheets[0]
        text = "\n".join(str(c) for row in sheet.iter_rows(max_row=25, max_col=6, values_only=True) for c in row)
    else:
        import xlrd

        sh = xlrd.open_workbook(str(path)).sheet_by_index(0)
        text = "\n".join(str(sh.cell_value(r, c)) for r in range(min(25, sh.nrows)) for c in range(min(6, sh.ncols)))
    if must_contain.lower() not in text.lower():
        raise SystemExit(f"{path} does not look like a statement (no {must_contain!r} found).")
    print(f"Validated statement header present in {path.name}.")


def file_into_corpus(path: Path, bank_dir: Path, bank_prefix: str, from_date: date, to_date: date) -> Path:
    dest = bank_dir / f"{bank_prefix}_statement_{from_date}_to_{to_date}{path.suffix.lower()}"
    if dest.exists():
        raise SystemExit(f"{dest} already exists; refusing to overwrite.")
    shutil.move(str(path), str(dest))
    dest.chmod(0o444)
    return dest
