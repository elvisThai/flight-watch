#!/usr/bin/env python3
"""Run flight-watch on this computer: python3 app.py

Serves the page at http://localhost:8000 and checks prices in the background for as long
as it's running. Settings and price history stay in the local/ folder, which git ignores.
"""

import argparse
import json
import os
import plistlib
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import flight_watch
from flight_watch import FlightWatchError

ROOT = Path(__file__).resolve().parent
PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/airports.json": ("airports.json", "application/json"),
}
# Changing any of these means the last check no longer answers the question.
SEARCH_KEYS = ("origins", "destinations", "outbound_dates", "return_dates", "min_nights",
               "max_nights", "adults", "children", "travel_class", "currency", "max_hours",
               "max_stops", "max_layover_hours")
MAX_BODY = 1_000_000
LOGIN_ITEM = "local.flight-watch"


class App:
    """Settings, price history and the checks. Everything is safe to call from any thread."""

    def __init__(self, folder):
        self.settings_path = folder / "settings.json"
        self.csv_path = folder / "prices.csv"
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.requested = set()
        self.running = None
        folder.mkdir(parents=True, exist_ok=True)
        self.settings = {"api_key": "", "topic": "", "watches": []}
        if self.settings_path.exists():
            try:
                self.settings.update(json.loads(self.settings_path.read_text(encoding="utf-8")))
            except ValueError:
                raise FlightWatchError(f"{self.settings_path} isn't valid JSON. "
                                       "Fix it, or delete it to start over") from None

    def save(self):
        # Write a new file and swap it in, so a crash can't leave half a file behind.
        temporary = self.settings_path.with_suffix(".tmp")
        with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                  "w", encoding="utf-8") as file:
            json.dump(self.settings, file, indent=2)
        os.replace(temporary, self.settings_path)

    def find(self, watch_id):
        for watch in self.settings["watches"]:
            if watch["id"] == watch_id:
                return watch
        raise FlightWatchError("That trip no longer exists")

    # What the page can ask for

    def state(self):
        rows = flight_watch.read_rows(self.csv_path)
        with self.lock:
            return {
                "has_key": bool(self.settings["api_key"]),
                "topic": self.settings["topic"],
                "watches": [self.summary(watch, rows) for watch in self.settings["watches"]],
            }

    def summary(self, watch, rows):
        today = date.today().isoformat()
        active = flight_watch.date_pairs(watch, today)
        latest = {}
        for row in self.rows_for(watch, rows):
            latest[row["outbound_date"], row["return_date"]] = row
        # Once every date has passed, keep showing the last prices.
        prices = [latest[p] for p in active or flight_watch.date_pairs(watch) if p in latest]
        return {
            **watch,
            "pairs": len(active),
            "best": min(prices, key=lambda row: float(row["price"]), default=None),
            "checking": watch["id"] == self.running or watch["id"] in self.requested,
            "next_run": None if watch["paused"] or not active else
            (watch["last_run"] or 0) + watch["interval_hours"] * 3600,
        }

    def rows_for(self, watch, rows):
        config = flight_watch.trip_config(watch, "", "", "", "", None)
        pairs = set(flight_watch.date_pairs(watch))
        return [row for row in rows if flight_watch.belongs(row, config)
                and (row["outbound_date"], row["return_date"]) in pairs]

    def history(self, watch_id):
        rows = flight_watch.read_rows(self.csv_path)
        with self.lock:
            return self.rows_for(self.find(watch_id), rows)

    def save_watch(self, data):
        clean = flight_watch.parse_watch(data)
        with self.lock:
            if data.get("id"):
                watch = self.find(data["id"])
                if any(watch[key] != clean[key] for key in SEARCH_KEYS):
                    watch.update(last_run=None, errors=[])
                watch.update(clean)
            else:
                watch = {"id": uuid.uuid4().hex[:8], **clean,
                         "paused": False, "last_run": None, "errors": []}
                self.settings["watches"].append(watch)
            self.save()
        self.wake.set()
        return {"id": watch["id"]}

    def delete_watch(self, data):
        with self.lock:
            self.settings["watches"].remove(self.find(data.get("id")))
            self.requested.discard(data.get("id"))
            self.save()

    def pause_watch(self, data):
        with self.lock:
            self.find(data.get("id"))["paused"] = bool(data.get("paused"))
            self.save()
        self.wake.set()

    def request_check(self, data):
        with self.lock:
            if not self.settings["api_key"]:
                raise FlightWatchError("Add your SerpApi key in Settings first")
            watch = self.find(data.get("id"))
            if not flight_watch.date_pairs(watch, date.today().isoformat()):
                raise FlightWatchError("Every departure date has passed. Edit the trip to add new ones")
            if watch["id"] != self.running:
                self.requested.add(watch["id"])
        self.wake.set()

    def save_settings(self, data):
        with self.lock:
            for key in ("api_key", "topic"):
                if key in data:
                    if not isinstance(data[key], str):
                        raise FlightWatchError("Settings must be text")
                    self.settings[key] = data[key].strip()
            if data.get("api_key"):
                # Try again now whatever failed with the old key.
                for watch in self.settings["watches"]:
                    if watch["errors"]:
                        watch.update(last_run=None, errors=[])
            self.save()
        self.wake.set()

    def test_alert(self, data):
        with self.lock:
            topic = self.settings["topic"]
        if not topic:
            raise FlightWatchError("Add an ntfy topic first")
        flight_watch.notify(topic, "flight-watch works", "You'll get price alerts here.")

    # Checks

    def next_due(self):
        """The id of a watch to check now, or None."""
        with self.lock:
            if not self.settings["api_key"]:
                return None
            if self.requested:
                return self.requested.pop()
            today, now = date.today().isoformat(), time.time()
            for watch in self.settings["watches"]:
                due = (watch["last_run"] or 0) + watch["interval_hours"] * 3600 <= now
                if due and not watch["paused"] and flight_watch.date_pairs(watch, today):
                    return watch["id"]
        return None

    def check(self, watch_id):
        """Check every date pair of a watch, and remember what failed."""
        with self.lock:
            try:
                watch = self.find(watch_id)
            except FlightWatchError:
                return  # Deleted while it was waiting.
            # Saved before searching, so a crash or restart can't use up searches in a loop.
            started = watch["last_run"] = time.time()
            self.running = watch_id
            self.save()
            watch = dict(watch)
            api_key, topic = self.settings["api_key"], self.settings["topic"]
        errors = []
        try:
            for outbound, back in flight_watch.date_pairs(watch, date.today().isoformat()):
                trip = flight_watch.trip_config(watch, outbound, back, api_key, topic, self.csv_path)
                try:
                    flight_watch.check_trip(trip)
                except FlightWatchError as error:
                    errors.append(f"{flight_watch.describe(trip)}: {error}")
                except Exception as error:  # Never let one odd answer end the background checks.
                    errors.append(f"{flight_watch.describe(trip)}: unexpected {type(error).__name__}")
        finally:
            for error in errors:
                print(f"Error: {error}", file=sys.stderr)
            with self.lock:
                self.running = None
                for current in self.settings["watches"]:
                    # Skip it if the search was edited meanwhile: these errors are about the old one.
                    if current["id"] == watch_id and current["last_run"] == started:
                        current["errors"] = errors
                self.save()

    def check_due(self):
        while (watch_id := self.next_due()) is not None:
            self.check(watch_id)

    def run_forever(self):
        while True:
            self.wake.clear()
            try:
                self.check_due()
            except Exception as error:
                print(f"Error: background check failed ({type(error).__name__}: {error})", file=sys.stderr)
            # Compare against the clock often, so checks catch up soon after the computer sleeps.
            self.wake.wait(30)


class Handler(BaseHTTPRequestHandler):
    app = None  # Set by make_server.

    def do_GET(self):
        if not self.allowed():
            return
        url = urlsplit(self.path)
        if url.path in PAGES:
            name, kind = PAGES[url.path]
            self.reply(200, (ROOT / "web" / name).read_bytes(), kind)
        elif url.path == "/api/state":
            self.answer(self.app.state)
        elif url.path == "/api/history":
            self.answer(self.app.history, parse_qs(url.query).get("id", [""])[0])
        else:
            self.reply_json(404, {"error": "Not found"})

    def do_POST(self):
        if not self.allowed():
            return
        action = {
            "/api/watch": self.app.save_watch,
            "/api/delete": self.app.delete_watch,
            "/api/pause": self.app.pause_watch,
            "/api/check": self.app.request_check,
            "/api/settings": self.app.save_settings,
            "/api/test-alert": self.app.test_alert,
        }.get(self.path)
        if not action:
            return self.reply_json(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= MAX_BODY:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            self.close_connection = True
            return self.reply_json(400, {"error": "Expected a JSON object"})
        self.answer(action, data)

    def allowed(self):
        """Only answer this computer's own page, not other websites open in the browser."""
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        ok = host.rsplit(":", 1)[0] in ("localhost", "127.0.0.1") \
            and origin in (None, f"http://{host}")
        if self.command == "POST":
            ok = ok and self.headers.get_content_type() == "application/json"
        if not ok:
            self.close_connection = True
            self.reply_json(403, {"error": "Not allowed"})
        return ok

    def answer(self, action, *args):
        try:
            result = action(*args)
            self.reply_json(200, {} if result is None else result)
        except FlightWatchError as error:
            self.reply_json(400, {"error": str(error)})

    def reply_json(self, status, data):
        self.reply(status, json.dumps(data).encode(), "application/json")

    def reply(self, status, body, kind):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # The page asks for updates every few seconds. Only checks are worth printing.


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this option would let two copies share a port, and both would run checks.
    allow_reuse_address = os.name != "nt"


def make_server(app, port):
    return Server(("127.0.0.1", port), type("AppHandler", (Handler,), {"app": app}))


def start_at_login(port):
    """Have macOS run the app in the background now and at every login."""
    plist = login_item_path()
    for name in ("Desktop", "Documents", "Downloads"):
        if Path.home() / name in ROOT.parents:
            raise FlightWatchError(
                f"macOS doesn't let background apps read your {name} folder. Move the "
                "flight-watch folder to your home folder, then run this again from there")
    stop_login_item()
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise FlightWatchError(f"Port {port} is in use. If flight-watch is open in another "
                                   "window, press Ctrl+C there, then run this again")
    log = ROOT / "local" / "app.log"
    log.parent.mkdir(exist_ok=True)
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps({
        "Label": LOGIN_ITEM,
        "ProgramArguments": [sys.executable, str(ROOT / "app.py"), "--no-browser", "--port", str(port)],
        "WorkingDirectory": str(ROOT),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
        "RunAtLoad": True,
        # Start again after a crash, but not after a clean exit. A restart can't repeat a
        # search, because each check saves its time before it searches.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 60,  # seconds, so something broken can't restart in a tight loop
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }))
    result = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)],
                            capture_output=True, text=True)
    if result.returncode:
        plist.unlink()
        raise FlightWatchError(f"macOS couldn't start it: {result.stderr.strip()}")
    for _ in range(20):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.5)
    raise FlightWatchError(f"It was set up but didn't start. The reason should be in {log}")


def login_item_path():
    if sys.platform != "darwin":
        raise FlightWatchError("Starting at login is only set up for Mac so far")
    return Path.home() / "Library" / "LaunchAgents" / f"{LOGIN_ITEM}.plist"


def stop_login_item():
    """Stop the background copy, if there is one, and don't start it at login any more."""
    plist = login_item_path()
    service = f"gui/{os.getuid()}/{LOGIN_ITEM}"
    subprocess.run(["launchctl", "bootout", service], capture_output=True)
    # It can take a moment to stop, and can't be set up again until it has.
    for _ in range(20):
        if subprocess.run(["launchctl", "print", service], capture_output=True).returncode:
            break
        time.sleep(0.5)
    plist.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="Watch flight prices from this computer.")
    parser.add_argument("--port", type=int, default=8000, help="default: 8000")
    parser.add_argument("--no-browser", action="store_true", help="don't open the page")
    parser.add_argument("--once", action="store_true",
                        help="check whatever is due, then exit (for cron or Task Scheduler)")
    login = parser.add_mutually_exclusive_group()
    login.add_argument("--start-at-login", action="store_true",
                       help="Mac: run in the background now and at every login")
    login.add_argument("--stop-at-login", action="store_true",
                       help="Mac: stop the background copy and undo --start-at-login")
    args = parser.parse_args()
    try:
        if args.start_at_login:
            start_at_login(args.port)
            print(f"flight-watch is running at http://localhost:{args.port} and will start "
                  "by itself when you log in.\nYou can close this window.")
            return 0
        if args.stop_at_login:
            stop_login_item()
            print("flight-watch no longer runs in the background or starts when you log in.")
            return 0
        app = App(ROOT / "local")
    except FlightWatchError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    if args.once:
        app.check_due()
        return 0

    try:
        server = make_server(app, args.port)
    except OSError:
        print(f"Error: port {args.port} is in use. flight-watch may already be running, "
              f"or try: python3 app.py --port {args.port + 1}", file=sys.stderr)
        return 1
    url = f"http://localhost:{args.port}"
    print(f"flight-watch is running at {url}\nKeep this window open to keep checking. "
          "Press Ctrl+C to stop.", flush=True)
    threading.Thread(target=app.run_forever, daemon=True).start()
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
