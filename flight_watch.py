#!/usr/bin/env python3
"""Check a flight route's price on Google Flights and alert via ntfy when it drops.

OUTBOUND_DATE and RETURN_DATE can each list several dates, separated by commas.
Every outbound and return pair is checked and alerted on separately.
"""

import csv
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

SERPAPI_URL = "https://serpapi.com/search.json"
FIELDS = ["checked_at", "origin", "destination", "outbound_date", "return_date",
          "currency", "price", "alerted", "target"]
REQUIRED = ["SERPAPI_KEY", "NTFY_TOPIC", "ORIGIN", "DESTINATION", "OUTBOUND_DATE", "TARGET_PRICE"]
TIMEOUT = 60
# Google Flights sometimes returns nothing for a search that works moments later.
# SerpApi keeps a search's answer for an hour, so retries ask it for a fresh search.
NO_RESULTS = "hasn't returned any results"
RETRIES = 2
RETRY_DELAY = 10  # seconds


class FlightWatchError(Exception):
    """A problem worth showing to the user without a traceback."""


def load_config(env):
    def get(name, default=""):
        return (env.get(name) or "").strip() or default

    missing = [name for name in REQUIRED if not get(name)]
    if missing:
        raise FlightWatchError("Missing required settings: " + ", ".join(missing))

    try:
        target = float(get("TARGET_PRICE"))
    except ValueError:
        target = math.nan
    if not math.isfinite(target) or target <= 0:
        raise FlightWatchError("TARGET_PRICE must be a positive number, such as 450")

    outbound_dates = parse_dates("OUTBOUND_DATE", get("OUTBOUND_DATE"))
    if not outbound_dates:
        raise FlightWatchError("Missing required settings: OUTBOUND_DATE")
    return_dates = parse_dates("RETURN_DATE", get("RETURN_DATE")) or [""]
    trips = [(out, back) for out in outbound_dates for back in return_dates
             if not back or back >= out]
    if not trips:
        raise FlightWatchError("Every RETURN_DATE is before every OUTBOUND_DATE")

    return {
        "api_key": get("SERPAPI_KEY"),
        "topic": get("NTFY_TOPIC"),
        "origin": get("ORIGIN"),
        "destination": get("DESTINATION"),
        "trips": trips,
        "currency": get("CURRENCY", "USD").upper(),
        "target": target,
        "csv_path": Path(get("PRICES_CSV", "data/prices.csv")),
        "page_url": get("PAGE_URL") or pages_url(get("GITHUB_REPOSITORY")),
    }


def parse_dates(name, value):
    """Comma-separated YYYY-MM-DD dates, in order and without repeats."""
    dates = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            datetime.strptime(part, "%Y-%m-%d")
            date.fromisoformat(part)
        except ValueError:
            raise FlightWatchError(f"{name} must be dates like 2027-03-14, "
                                   "separated by commas") from None
        if part not in dates:
            dates.append(part)
    return sorted(dates)


def short_date(value):
    day = date.fromisoformat(value)
    return f"{day:%b} {day.day}"


def describe(trip):
    out = short_date(trip["outbound_date"])
    return f"{out} to {short_date(trip['return_date'])}" if trip["return_date"] else f"{out}, one way"


def pages_url(repository):
    """Turn "owner/repo" (set by GitHub Actions) into its GitHub Pages URL."""
    owner, _, repo = repository.partition("/")
    if not repo:
        return ""
    host = f"{owner.lower()}.github.io"
    return f"https://{host}/" if repo.lower() == host else f"https://{host}/{repo}/"


class NoResults(FlightWatchError):
    """SerpApi's "no results" error, which is often temporary."""


def fetch_results(config):
    for attempt in range(RETRIES + 1):
        try:
            return fetch_once(config, fresh=attempt > 0)
        except NoResults:
            if attempt == RETRIES:
                raise
            time.sleep(RETRY_DELAY)


def fetch_once(config, fresh=False):
    params = {
        "engine": "google_flights",
        "departure_id": config["origin"],
        "arrival_id": config["destination"],
        "outbound_date": config["outbound_date"],
        "currency": config["currency"],
        "hl": "en",
        "type": "1" if config["return_date"] else "2",
        "api_key": config["api_key"],
    }
    if config["return_date"]:
        params["return_date"] = config["return_date"]
    if fresh:
        params["no_cache"] = "true"

    try:
        with urllib.request.urlopen(f"{SERPAPI_URL}?{urllib.parse.urlencode(params)}",
                                    timeout=TIMEOUT) as response:
            results = json.load(response)
    except urllib.error.HTTPError as error:
        try:
            detail = json.load(error).get("error", "")
        except (ValueError, AttributeError, OSError):
            detail = ""
        detail = str(detail).replace(config["api_key"], "***")
        raise FlightWatchError(f"SerpApi returned HTTP {error.code}. {detail}".strip()) from None
    except (OSError, ValueError) as error:
        raise FlightWatchError(f"Could not read from SerpApi ({type(error).__name__})") from None

    if not isinstance(results, dict):
        raise FlightWatchError("SerpApi returned an unexpected response")
    if results.get("error"):
        detail = str(results["error"]).replace(config["api_key"], "***")
        error = NoResults if NO_RESULTS in detail else FlightWatchError
        raise error(f"SerpApi error: {detail}")
    return results


def lowest_price(results):
    flights = (results.get("best_flights") or []) + (results.get("other_flights") or [])
    candidates = [flight.get("price") for flight in flights]
    candidates.append((results.get("price_insights") or {}).get("lowest_price"))
    prices = [p for p in candidates
              if isinstance(p, (int, float)) and not isinstance(p, bool) and p > 0]
    if not prices:
        raise FlightWatchError("SerpApi returned no prices for this route and these dates")
    return min(prices)


def last_alerted_price(config):
    """Most recent price alerted on for this exact route, dates and currency, or None."""
    path = config["csv_path"]
    if not path.exists():
        return None
    last = None
    keys = ("origin", "destination", "outbound_date", "return_date", "currency")
    with path.open(newline="", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            if row.get("alerted") == "true" and all(row.get(k) == config[k] for k in keys):
                last = float(row["price"])
    return last


def should_alert(price, target, last_alerted):
    return price < target and (last_alerted is None or price < last_alerted)


def append_row(config, price, alerted):
    path = config["csv_path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, FIELDS, lineterminator="\n")
        if is_new:
            writer.writeheader()
        writer.writerow({
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "origin": config["origin"],
            "destination": config["destination"],
            "outbound_date": config["outbound_date"],
            "return_date": config["return_date"],
            "currency": config["currency"],
            "price": f"{price:.12g}",
            "alerted": "true" if alerted else "false",
            "target": f"{config['target']:.12g}",
        })


def send_alert(config, price):
    topic = config["topic"]
    if not topic.startswith(("https://", "http://")):
        topic = "https://ntfy.sh/" + urllib.parse.quote(topic, safe="")
    dates = config["outbound_date"]
    dates += f" to {config['return_date']}" if config["return_date"] else " (one way)"
    route = f"{config['origin']} to {config['destination']}"
    headers = {
        "Title": f"{route}, {describe(config)}: {config['currency']} {price:,.12g}",
        "Priority": "high",
        "Tags": "airplane",
        "User-Agent": "flight-watch",
    }
    if config["page_url"]:
        headers["Click"] = config["page_url"]
    body = (f"{route}, {dates}\nNow {config['currency']} {price:,.12g}, "
            f"below your target of {config['currency']} {config['target']:,.12g}.")
    try:
        # Never include the topic in errors: anyone who knows it can read the alerts.
        request = urllib.request.Request(topic, data=body.encode("utf-8"),
                                         headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=TIMEOUT):
            pass
    except urllib.error.HTTPError as error:
        raise FlightWatchError(f"ntfy returned HTTP {error.code}") from None
    except (OSError, ValueError) as error:
        raise FlightWatchError(f"Could not reach ntfy ({type(error).__name__})") from None


def run(env):
    config = load_config(env)
    failures = []
    for outbound, back in config["trips"]:
        trip = {**config, "outbound_date": outbound, "return_date": back}
        try:
            check_trip(trip)
        except FlightWatchError as error:
            failures.append(f"{describe(trip)}: {error}")
    # Report every failed pair together, after the others have been checked and saved.
    if failures:
        raise FlightWatchError("\n".join(failures))


def check_trip(config):
    price = lowest_price(fetch_results(config))
    alert = should_alert(price, config["target"], last_alerted_price(config))

    failure = None
    if alert:
        try:
            send_alert(config, price)
        except FlightWatchError as error:
            failure = error

    # A failed alert is saved as not alerted, so the next run tries again.
    append_row(config, price, alert and failure is None)
    outcome = "alert failed" if failure else "alert sent" if alert else "no alert"
    print(f"{config['origin']} to {config['destination']}, {describe(config)}: "
          f"{config['currency']} {price:,.12g} ({outcome})")
    if failure:
        raise failure


def main():
    try:
        run(os.environ)
    except FlightWatchError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
