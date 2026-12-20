#!/usr/bin/env python3
"""Check a flight route's price on Google Flights and alert via ntfy when it drops.

OUTBOUND_DATE and RETURN_DATE can each list several dates, separated by commas.
Every outbound and return pair is checked and alerted on separately.

The trip can also be set in config.json (CONFIG_FILE). Its settings take the place of
the matching environment variables. "flight_watch.py change-trip", run by the Change
trip workflow, writes it from NEW_ORIGIN, NEW_OUTBOUND_DATE and so on.

MAX_DURATION_HOURS, MAX_STOPS and MAX_LAYOVER_HOURS limit which flights count.
They apply to the outbound flight only: in a round-trip search, Google returns
outbound flights, each priced as a full round trip with its cheapest return.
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
          "currency", "price", "alerted", "target",
          # The outbound flight behind the price, and the limits it was chosen under.
          "airline", "flight_numbers", "departs", "arrives", "duration_min", "stops",
          "layovers", "limits"]
REQUIRED = ["SERPAPI_KEY", "NTFY_TOPIC", "ORIGIN", "DESTINATION", "OUTBOUND_DATE", "TARGET_PRICE"]
TIMEOUT = 60
# Google Flights sometimes returns nothing for a search that works moments later.
# SerpApi keeps a search's answer for an hour, so retries ask it for a fresh search.
NO_RESULTS = "hasn't returned any results"
RETRIES = 2
RETRY_DELAY = 10  # seconds


# config.json keys and the settings they stand for.
TRIP_FILE_KEYS = {
    "origin": "ORIGIN", "destination": "DESTINATION",
    "outbound_dates": "OUTBOUND_DATE", "return_dates": "RETURN_DATE",
    "target_price": "TARGET_PRICE", "currency": "CURRENCY",
    "max_duration_hours": "MAX_DURATION_HOURS", "max_stops": "MAX_STOPS",
    "max_layover_hours": "MAX_LAYOVER_HOURS",
}


class FlightWatchError(Exception):
    """A problem worth showing to the user without a traceback."""


def with_trip_file(env):
    """The settings, with those in config.json (if there is one) in place of the variables."""
    path = trip_file_path(env)
    if not path.exists():
        return env
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        raise FlightWatchError(f"{path} is not valid JSON") from None
    if not isinstance(data, dict):
        raise FlightWatchError(f"{path} must hold an object, such as {{\"origin\": \"SFO\"}}")
    settings = dict(env)
    for key, name in TRIP_FILE_KEYS.items():
        if key not in data:
            continue
        value = data[key]
        # null or [] clears the setting, so a limit or a return date can be taken off.
        if value is None:
            settings[name] = ""
        elif isinstance(value, list):
            settings[name] = ",".join(str(item) for item in value)
        else:
            settings[name] = str(value)
    return settings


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

    max_hours = optional_number(get, "MAX_DURATION_HOURS")
    max_stops = optional_number(get, "MAX_STOPS", whole=True)
    max_layover = optional_number(get, "MAX_LAYOVER_HOURS")

    return {
        "max_minutes": None if max_hours is None else round(max_hours * 60),
        "max_stops": max_stops,
        "max_layover_minutes": None if max_layover is None else round(max_layover * 60),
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


def optional_number(get, name, whole=False):
    """A setting that may be left blank. Zero is allowed only for whole numbers (nonstop)."""
    value = get(name)
    if not value:
        return None
    try:
        number = float(value)
    except ValueError:
        number = math.nan
    if not math.isfinite(number) or number < 0 or (whole and number != int(number)) \
            or (not whole and number == 0):
        kind = "a whole number, such as 1" if whole else "a positive number of hours, such as 13"
        raise FlightWatchError(f"{name} must be {kind}")
    return int(number) if whole else number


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


def is_price(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def has_limits(config):
    return any(config[k] is not None for k in ("max_minutes", "max_stops", "max_layover_minutes"))


def describe_limits(config):
    parts = []
    if config["max_minutes"] is not None:
        parts.append(f"{hours(config['max_minutes'])} max")
    if config["max_stops"] is not None:
        parts.append("nonstop" if config["max_stops"] == 0 else
                     f"{config['max_stops']} stop{'s' if config['max_stops'] > 1 else ''} max")
    if config["max_layover_minutes"] is not None:
        parts.append(f"layovers {hours(config['max_layover_minutes'])} max")
    return ", ".join(parts)


def hours(minutes):
    whole, rest = divmod(int(minutes), 60)
    return f"{whole}h {rest:02d}m" if rest else f"{whole}h"


def fits_limits(option, config):
    """Whether an outbound flight option is within the configured limits."""
    legs = option.get("flights") or []
    layovers = option.get("layovers") or []
    duration = option.get("total_duration")
    if config["max_minutes"] is not None:
        if not isinstance(duration, (int, float)) or duration > config["max_minutes"]:
            return False
    if config["max_stops"] is not None and (not legs or len(legs) - 1 > config["max_stops"]):
        return False
    if config["max_layover_minutes"] is not None:
        waits = [stop.get("duration") for stop in layovers]
        if any(not isinstance(w, (int, float)) or w > config["max_layover_minutes"] for w in waits):
            return False
    return True


def flight_details(option):
    """The parts of a flight option worth saving and showing."""
    legs = option.get("flights") or []
    if not legs:
        return {}
    airlines = []
    for leg in legs:
        if leg.get("airline") and leg["airline"] not in airlines:
            airlines.append(leg["airline"])
    stops = [f"{stop.get('id') or stop.get('name', '?')} {hours(stop['duration'])}"
             + (" overnight" if stop.get("overnight") else "")
             for stop in option.get("layovers") or [] if isinstance(stop.get("duration"), (int, float))]
    duration = option.get("total_duration")
    return {
        "airline": " + ".join(airlines),
        "flight_numbers": ", ".join(leg["flight_number"] for leg in legs if leg.get("flight_number")),
        "departs": (legs[0].get("departure_airport") or {}).get("time", ""),
        "arrives": (legs[-1].get("arrival_airport") or {}).get("time", ""),
        "duration_min": str(int(duration)) if isinstance(duration, (int, float)) else "",
        "stops": str(len(legs) - 1),
        "layovers": "; ".join(stops),
    }


def cheapest(results, config):
    """Lowest price and its flight's details, counting only flights within the limits."""
    options = (results.get("best_flights") or []) + (results.get("other_flights") or [])
    priced = [o for o in options if is_price(o.get("price"))]
    choices = [(o["price"], flight_details(o)) for o in priced if fits_limits(o, config)]
    # Google's overall lowest price isn't tied to a flight, so it can't be checked against
    # the limits. Use it only when there are none.
    insight = (results.get("price_insights") or {}).get("lowest_price")
    if not has_limits(config) and is_price(insight):
        choices.append((insight, {}))
    if not choices:
        if priced:
            raise FlightWatchError(f"No flights within your limits ({describe_limits(config)})")
        raise FlightWatchError("SerpApi returned no prices for this route and these dates")
    # On a tie, prefer the choice that comes with flight details.
    return min(choices, key=lambda c: (c[0], not c[1]))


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


def upgrade_csv(path):
    """Rewrite an older CSV with today's columns, leaving new columns blank in old rows."""
    with path.open(newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames == FIELDS:
            return
        rows = list(reader)
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, FIELDS, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def append_row(config, price, alerted, details):
    path = config["csv_path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists() or path.stat().st_size == 0
    if not is_new:
        upgrade_csv(path)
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
            **details,
            "limits": describe_limits(config),
        })


def clock(value):
    """ "2027-04-30 18:30" -> "Apr 30 6:30 PM" (local time at that airport)."""
    try:
        moment = datetime.strptime(value, "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return value or "?"
    return f"{moment:%b} {moment.day} {moment.hour % 12 or 12}:{moment:%M %p}"


def describe_flight(details):
    if not details:
        return ""
    stops = int(details["stops"])
    via = f", via {details['layovers']}" if details["layovers"] else ""
    length = f", {hours(int(details['duration_min']))}" if details["duration_min"] else ""
    return (f"Outbound: {details['airline']} {details['flight_numbers']}".rstrip() +
            f", leaves {clock(details['departs'])}, lands {clock(details['arrives'])}{length}, "
            f"{'nonstop' if stops == 0 else str(stops) + (' stop' if stops == 1 else ' stops')}{via}.")


def send_alert(config, price, details):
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
    if details:
        body += "\n" + describe_flight(details)
    notify(config, headers, body)


def send_trip_changed(config, prices):
    """One notification after the trip is changed, with the new trip's cheapest price."""
    trip, price = min(prices, key=lambda p: p[1])
    route = f"{config['origin']} to {config['destination']}"
    currency = config["currency"]
    headers = {"Title": f"Trip changed: {route}", "Tags": "airplane", "User-Agent": "flight-watch"}
    if config["page_url"]:
        headers["Click"] = config["page_url"]
    count = len(config["trips"])
    body = (f"Now watching {route}, {count} date {'pair' if count == 1 else 'pairs'}.\n"
            f"Cheapest now {currency} {price:,.12g} ({describe(trip)}).\n"
            f"You'll get an alert below {currency} {config['target']:,.12g}.")
    notify(config, headers, body)


def notify(config, headers, body):
    topic = config["topic"]
    if not topic.startswith(("https://", "http://")):
        topic = "https://ntfy.sh/" + urllib.parse.quote(topic, safe="")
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
    failures, prices = [], []
    for outbound, back in config["trips"]:
        trip = {**config, "outbound_date": outbound, "return_date": back}
        try:
            check_trip(trip, prices)
        except FlightWatchError as error:
            failures.append(f"{describe(trip)}: {error}")
    # TRIP_CHANGED is set by the workflow when it runs because config.json changed.
    if (env.get("TRIP_CHANGED") or "").strip().lower() == "true" and prices:
        try:
            send_trip_changed(config, prices)
        except FlightWatchError as error:
            failures.append(f"Trip changed notification: {error}")
    # Report every failed pair together, after the others have been checked and saved.
    if failures:
        raise FlightWatchError("\n".join(failures))


def check_trip(config, prices):
    price, details = cheapest(fetch_results(config), config)
    prices.append((config, price))
    alert = should_alert(price, config["target"], last_alerted_price(config))

    failure = None
    if alert:
        try:
            send_alert(config, price, details)
        except FlightWatchError as error:
            failure = error

    # A failed alert is saved as not alerted, so the next run tries again.
    append_row(config, price, alert and failure is None, details)
    outcome = "alert failed" if failure else "alert sent" if alert else "no alert"
    print(f"{config['origin']} to {config['destination']}, {describe(config)}: "
          f"{config['currency']} {price:,.12g} ({outcome})")
    if failure:
        raise failure


def trip_file_path(env):
    return Path((env.get("CONFIG_FILE") or "").strip() or "config.json")


def change_trip(env):
    """Write config.json from the Change trip form (NEW_* settings) and return the new trip.

    A blank answer keeps the current setting. "none" clears the return dates (one way)
    or a limit.
    """
    settings = with_trip_file(env)
    for name in TRIP_FILE_KEYS.values():
        new = (env.get("NEW_" + name) or "").strip()
        if new.lower() == "none":
            if name in REQUIRED:
                raise FlightWatchError(f"{name} can't be none")
            settings[name] = ""
        elif new:
            settings[name] = new

    # Check the new trip the same way a price check would, before saving it.
    config = load_config({**settings, "SERPAPI_KEY": "-", "NTFY_TOPIC": "-"})
    for name in ("ORIGIN", "DESTINATION"):
        code = settings[name].strip().upper()
        if len(code) != 3 or not code.isalpha():
            raise FlightWatchError(f"{name} must be a 3-letter airport code, such as YYZ")
        settings[name] = code
    if settings["ORIGIN"] == settings["DESTINATION"]:
        raise FlightWatchError("ORIGIN and DESTINATION are the same airport")
    today = datetime.now(timezone.utc).date().isoformat()
    if any(out < today for out, _ in config["trips"]):
        raise FlightWatchError("OUTBOUND_DATE must be today or later")

    def number(name):
        value = (settings.get(name) or "").strip()
        if not value:
            return None
        value = float(value)
        return int(value) if value == int(value) else value

    trip = {
        "origin": settings["ORIGIN"],
        "destination": settings["DESTINATION"],
        "outbound_dates": sorted({out for out, _ in config["trips"]}),
        "return_dates": sorted({back for _, back in config["trips"] if back}),
        "target_price": number("TARGET_PRICE"),
        "currency": config["currency"],
        "max_duration_hours": number("MAX_DURATION_HOURS"),
        "max_stops": number("MAX_STOPS"),
        "max_layover_hours": number("MAX_LAYOVER_HOURS"),
    }
    trip_file_path(env).write_text(json.dumps(trip, indent=2) + "\n", encoding="utf-8")
    back = trip["return_dates"]
    print(f"Now watching {trip['origin']} to {trip['destination']}, leaving "
          f"{' or '.join(map(short_date, trip['outbound_dates']))}"
          + (f", returning {' or '.join(map(short_date, back))}" if back else ", one way")
          + f". Alert below {trip['currency']} {trip['target_price']:,}.")
    return trip


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv[:1] == ["change-trip"]:
            change_trip(os.environ)
            return 0
        run(with_trip_file(os.environ))
    except FlightWatchError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
