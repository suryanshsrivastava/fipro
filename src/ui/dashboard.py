import json
import threading
import webbrowser
from collections import defaultdict
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from src.config import Settings
from src.connectors.gmail import load_password_hints
from src.core.annotations import overlay_labels, set_category_many, set_label, set_rule
from src.core.application import statement_gaps
from src.core.budgets import load_budgets, seed_budgets, set_budget
from src.core.card_dues import card_dues
from src.core.ingestion import discover_files
from src.core.monthly import available_months, default_month, month_summary
from src.core.orchestrator import process_pipeline
from src.core.parser_registry import is_locked_statement
from src.core.statement_passwords import load_statement_passwords
from src.core.suggestions import confident_suggestions
from src.core.tasks import add_task, all_tasks, set_task
from src.exporters.report import summarize_pipeline_run
from src.ui.dashboard_data import load_csv_data as _load_csv_data

_STATIC = Path(__file__).parent / "static"
# URL name -> (file, content type). Paths come from this table, never from the request.
_STATIC_FILES = {
    name: (_STATIC / name, content_type)
    for name, content_type in {"dashboard.css": "text/css", "dashboard.js": "text/javascript"}.items()
}


def _html_template() -> str:
    return (_STATIC / "index.html").read_text()


def load_csv_data(csv_path: str) -> list[dict]:
    """Compatibility wrapper around normalized dashboard data loader."""
    return _load_csv_data(csv_path)


def locked_statements(settings: Settings) -> list[dict]:
    """Statements that cannot be opened with the saved passwords, grouped by bank, with any saved Gmail hint."""
    passwords = load_statement_passwords(settings.paths.statement_passwords)
    by_bank: dict[str, list[str]] = defaultdict(list)
    for crawled in discover_files(settings):
        bank = crawled.metadata.get("bank", "UNKNOWN")
        if is_locked_statement(crawled.filepath, bank, passwords):
            by_bank[bank].append(crawled.filename)
    hints = load_password_hints(settings.paths.password_hints)
    return [
        {
            "bank": bank,
            "files": sorted(files),
            "hint": hints.get(bank, {}).get("hint"),
            "received": hints.get(bank, {}).get("received"),
        }
        for bank, files in sorted(by_bank.items())
    ]


def _script_json(value: object) -> str:
    """JSON safe to inline in <script>: email-derived text must not be able to close the tag."""
    return json.dumps(value, default=str).replace("<", "\\u003c")


def build_server(csv_path: str, port: int, settings: Settings | None = None) -> ThreadingHTTPServer:
    def current_rows() -> list[dict]:
        rows = load_csv_data(csv_path) if Path(csv_path).exists() else []
        if settings:
            overlay_labels(rows, settings.paths.annotations, settings.paths.category_rules)
        return rows

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/" or self.path == "/index.html":
                locked = locked_statements(settings) if settings else []
                suggestions = confident_suggestions(settings.paths.suggestions) if settings else {}
                html = (
                    _html_template()
                    .replace("{{DATA}}", _script_json(current_rows()))
                    .replace("{{LOCKED}}", _script_json(locked))
                    .replace("{{DUES}}", _script_json(card_dues(settings, current_rows()) if settings else []))
                    .replace("{{GAPS}}", _script_json(statement_gaps(settings.paths.input) if settings else []))
                    .replace("{{SUGGESTIONS}}", _script_json(suggestions))
                )
                self._send(200, "text/html; charset=utf-8", html.encode())
            elif self.path.startswith("/static/") and self.path[8:] in _STATIC_FILES:
                static_file, content_type = _STATIC_FILES[self.path[8:]]
                self._send(200, content_type + "; charset=utf-8", static_file.read_bytes())
            elif self.path == "/tasks" and settings:
                rows = current_rows()
                self._send_json(
                    200,
                    all_tasks(
                        rows,
                        card_dues(settings, rows),
                        statement_gaps(settings.paths.input),
                        date.today(),
                        settings.paths.tasks,
                        str(Path.cwd()),
                    ),
                )
            elif self.path.split("?")[0] == "/month":
                rows = current_rows()
                months = available_months(rows)
                asked = parse_qs(urlsplit(self.path).query).get("m", [""])[0]
                month = asked if asked in months else default_month(months, date.today())
                self._send_json(
                    200,
                    {
                        "months": months,
                        "summary": month_summary(rows, month) if month else None,
                        "budgets": load_budgets(settings.paths.budgets) if settings else {},
                    },
                )
            elif self.path == "/data":
                self._send_json(200, current_rows())
            else:
                self._send(404, "text/plain", b"")

        def do_POST(self):
            if self.path not in ("/unlock", "/annotate", "/accept", "/task", "/budget") or settings is None:
                self._send_json(404, {"error": "not found"})
                return
            # JSON-only + same-origin: a page on another site cannot trigger processing through the browser.
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self._send_json(415, {"error": "expected application/json"})
                return
            # Checking Host as well as Origin also blocks DNS-rebinding pages that resolve to 127.0.0.1.
            local_hosts = {f"localhost:{server.server_port}", f"127.0.0.1:{server.server_port}"}
            origin = self.headers.get("Origin")
            if self.headers.get("Host") not in local_hosts or (
                origin is not None and origin not in {f"http://{h}" for h in local_hosts}
            ):
                self._send_json(403, {"error": "cross-origin request refused"})
                return
            if self.path == "/annotate":
                self._annotate(settings)
                return
            if self.path == "/accept":
                self._accept(settings)
                return
            if self.path == "/task":
                self._task(settings)
                return
            if self.path == "/budget":
                self._budget(settings)
                return
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                passwords = {str(bank).upper(): str(pw) for bank, pw in body.get("passwords", {}).items() if pw}
                run = process_pipeline(settings, passwords=passwords)
            except Exception as exc:  # report to the page; the server keeps running
                self._send_json(500, {"error": f"Processing failed: {exc}"})
                return
            self._send_json(
                200,
                {
                    "lines": summarize_pipeline_run(run),
                    "locked": [Path(path).name for path in run.locked_files],
                },
            )

        def _annotate(self, settings: Settings) -> None:
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                set_label(settings.paths.annotations, str(body["hash"]), str(body["field"]), str(body["value"]))
            except (KeyError, ValueError) as exc:  # bad request from the page, not a server fault
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True})

        def _budget(self, settings: Settings) -> None:
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if body.get("seed"):
                    added = seed_budgets(settings.paths.budgets, current_rows(), str(body["seed"]))
                    self._send_json(200, {"ok": True, "added": added})
                    return
                set_budget(settings.paths.budgets, str(body["category"]), float(body["amount"]))
            except (KeyError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True})

        def _task(self, settings: Settings) -> None:
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if body.get("title"):
                    task_id = add_task(
                        settings.paths.tasks,
                        str(body["title"]),
                        str(body.get("detail", "")),
                        str(body.get("owner", "you")),
                        int(body.get("priority", 2)),
                    )
                    self._send_json(200, {"ok": True, "id": task_id})
                    return
                set_task(settings.paths.tasks, str(body["id"]), status=body.get("status"), note=body.get("note"))
            except (KeyError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True})

        def _accept(self, settings: Settings) -> None:
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                category = str(body["category"])
                if body.get("remember"):  # every transaction of this counterparty was approved: one rule covers them
                    set_rule(settings.paths.category_rules, str(body["counterparty"]), category)
                else:  # some were unticked, so a rule would wrongly cover them: label only the approved ones
                    set_category_many(settings.paths.annotations, [str(h) for h in body["hashes"]], category)
            except (KeyError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True})

        def _send_json(self, status: int, payload: object) -> None:
            self._send(status, "application/json", json.dumps(payload, default=str).encode())

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass  # silence request logs

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)  # port 0 picks a free port; handlers read the bound one
    return server


def serve_dashboard(
    csv_path: str = "corpus/output/dashboard_data.csv",
    port: int = 8080,
    open_browser: bool = False,
    settings: Settings | None = None,
):
    Path(csv_path).parent.mkdir(parents=True, exist_ok=True)
    server = build_server(csv_path, port, settings)
    url = f"http://localhost:{port}"
    print(f"Dashboard: {url}")
    if open_browser:
        webbrowser.open(url)
    server.serve_forever()


def start_dashboard_thread(
    csv_path: str = "corpus/output/dashboard_data.csv", port: int = 8080, open_browser: bool = False
):
    t = threading.Thread(target=serve_dashboard, args=(csv_path, port, open_browser), daemon=True)
    t.start()
    return t
