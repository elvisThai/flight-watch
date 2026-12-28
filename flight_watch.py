"""Check flight prices on Google Flights and alert via ntfy when they drop.

This is the part that searches, picks a price, records it and alerts. app.py is what
you run: it serves the page, keeps your settings and decides when to check.

A "watch" is one trip to follow. It can list several airports, departure dates and
return dates. The airports are searched together. Every pair of dates is checked and
alerted on separately.

The length, stop and layover limits apply to the outbound flight only: in a round-trip
search, Google returns outbound flights, each priced as a full round trip with its
cheapest return.
"""

import csv
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone

SERPAPI_URL = "https://serpapi.com/search.json"
FIELDS = ["checked_at", "origin", "destination", "outbound_date", "return_date",
          "currency", "price", "alerted", "target",
          # The outbound flight behind the price, and the limits it was chosen under.
          "airline", "flight_numbers", "departs", "arrives", "duration_min", "stops",
          "layovers", "limits",
          # The watch the price belongs to, who is flying, and the airports flown through.
          "watch", "adults", "children", "travel_class", "route"]
# Rows from before a column existed count as this.
OLD_ROW = {"adults": "1", "children": "0", "travel_class": "economy"}
CLASSES = {"economy": "1", "premium": "2", "business": "3", "first": "4"}
MAX_PAIRS = 50
TIMEOUT = 60
# Google Flights sometimes returns nothing for a search that works moments later.
# SerpApi keeps a search's answer for an hour, so retries ask it for a fresh search.
NO_RESULTS = "hasn't returned any results"
RETRIES = 2
RETRY_DELAY = 10  # seconds
CSV_LOCK = threading.Lock()


class FlightWatchError(Exception):
    """A problem worth showing to the user without a traceback."""


def parse_watch(data):
    """Check a watch's settings and return them tidied up, or explain what's wrong."""
    if not isinstance(data, dict):
        raise FlightWatchError("Expected a watch")
    watch = {
        "name": str(data.get("name") or "").strip()[:80],
        "origins": airports("From", data.get("origins")),
        "destinations": airports("To", data.get("destinations")),
        "outbound_dates": dates("Departure dates", data.get("outbound_dates")),
        "return_dates": dates("Return dates", data.get("return_dates")),
        "min_nights": number(data, "min_nights", "Fewest nights", whole=True),
        "max_nights": number(data, "max_nights", "Most nights", whole=True),
        "adults": number(data, "adults", "Adults", whole=True, low=1, high=9, default=1),
        "children": number(data, "children", "Children", whole=True, high=8, default=0),
        "travel_class": data.get("travel_class") or "economy",
        "currency": str(data.get("currency") or "USD").strip().upper(),
        "target": number(data, "target", "Target price"),
        "max_hours": number(data, "max_hours", "Longest flight"),
        "max_stops": number(data, "max_stops", "Most stops", whole=True),
        "max_layover_hours": number(data, "max_layover_hours", "Longest layover"),
        "interval_hours": number(data, "interval_hours", "Hours between checks",
                                 low=1, high=168, default=12),
    }
    if not watch["origins"]:
        raise FlightWatchError("Choose at least one airport to fly from")
    if not watch["destinations"]:
        raise FlightWatchError("Choose at least one airport to fly to")
    if set(watch["origins"]) & set(watch["destinations"]):
        raise FlightWatchError("The same airport is in both From and To")
    if not watch["outbound_dates"]:
        raise FlightWatchError("Add at least one departure date")
    if watch["travel_class"] not in CLASSES:
        raise FlightWatchError("Cabin must be economy, premium, business or first")
    if not re.fullmatch("[A-Z]{3}", watch["currency"]):
        raise FlightWatchError("Currency must be a 3-letter code, such as USD")
    if watch["adults"] + watch["children"] > 9:
        raise FlightWatchError("Google Flights allows up to 9 passengers")
    pairs = len(date_pairs(watch))
    if not pairs:
        raise FlightWatchError("No return date fits: each is before you leave, "
                               "or outside the nights you set")
    if pairs > MAX_PAIRS:
        raise FlightWatchError(f"That's {pairs} date pairs, and each one is a search. "
                               f"The most is {MAX_PAIRS}, so remove some dates")
    return watch


def items(label, values):
    if values is None:
        return []
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise FlightWatchError(f"{label} must be a list")
    return [v.strip() for v in values if v.strip()]


def airports(label, values):
    codes = list(dict.fromkeys(v.upper() for v in items(label, values)))
    for code in codes:
        if not re.fullmatch("[A-Z]{3}", code):
            raise FlightWatchError(f"{label} must use 3-letter airport codes, such as SFO")
    return codes


def dates(label, values):
    days = set(items(label, values))
    for day in days:
        try:
            datetime.strptime(day, "%Y-%m-%d")
            date.fromisoformat(day)
        except ValueError:
            raise FlightWatchError(f"{label} must be dates like 2027-03-14") from None
    return sorted(days)


def number(data, key, label, whole=False, low=None, high=None, default=None):
    """A number that may be left blank. Zero is allowed only for whole numbers (nonstop)."""
    value = data.get(key)
    if value is None or value == "":
        return default
    try:
        result = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        result = math.nan
    if not math.isfinite(result) or result < 0 or (whole and result != int(result)) \
            or (not whole and result == 0):
        raise FlightWatchError(f"{label} must be a {'whole' if whole else 'positive'} number")
    if (low is not None and result < low) or (high is not None and result > high):
        raise FlightWatchError(f"{label} must be " + (f"from {low} to {high}" if low is not None
                                                      else f"{high} or less"))
    return int(result) if result == int(result) else result


def date_pairs(watch, today=""):
    """Every (outbound, return) pair to search, leaving out departures before today."""
    pairs = []
    for out in watch["outbound_dates"]:
        if out < today:
            continue
        for back in watch["return_dates"] or [""]:
            if back:
                nights = (date.fromisoformat(back) - date.fromisoformat(out)).days
                if nights < (watch["min_nights"] or 0) or \
                        (watch["max_nights"] is not None and nights > watch["max_nights"]):
                    continue
            pairs.append((out, back))
    return pairs


def trip_config(watch, outbound, back, api_key, topic, csv_path):
    """Everything needed to check one date pair of a watch."""
    minutes = lambda value: None if value is None else round(value * 60)
    return {
        "api_key": api_key,
        "topic": topic,
        "csv_path": csv_path,
        "watch": watch["id"],
        "origin": ",".join(watch["origins"]),
        "destination": ",".join(watch["destinations"]),
        "outbound_date": outbound,
        "return_date": back,
        "currency": watch["currency"],
        "target": watch["target"],
        "adults": str(watch["adults"]),
        "children": str(watch["children"]),
        "travel_class": watch["travel_class"],
        "max_minutes": minutes(watch["max_hours"]),
        "max_stops": watch["max_stops"],
        "max_layover_minutes": minutes(watch["max_layover_hours"]),
    }


def short_date(value):
    day = date.fromisoformat(value)
    return f"{day:%b} {day.day}"


def describe_route(config):
    return " to ".join(config[k].replace(",", "/") for k in ("origin", "destination"))


def describe(trip):
    out = short_date(trip["outbound_date"])
    return f"{out} to {short_date(trip['return_date'])}" if trip["return_date"] else f"{out}, one way"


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
        "adults": config["adults"],
        "children": config["children"],
        "travel_class": CLASSES[config["travel_class"]],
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
    airports = [(legs[0].get("departure_airport") or {}).get("id")]
    airports += [(leg.get("arrival_airport") or {}).get("id") for leg in legs]
    return {
        "airline": " + ".join(airlines),
        "flight_numbers": ", ".join(leg["flight_number"] for leg in legs if leg.get("flight_number")),
        "departs": (legs[0].get("departure_airport") or {}).get("time", ""),
        "arrives": (legs[-1].get("arrival_airport") or {}).get("time", ""),
        "duration_min": str(int(duration)) if isinstance(duration, (int, float)) else "",
        "stops": str(len(legs) - 1),
        "layovers": "; ".join(stops),
        "route": "-".join(airports) if all(airports) else "",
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


def read_rows(path):
    with CSV_LOCK:
        if not path.exists():
            return []
        with path.open(newline="", encoding="utf-8") as file:
            return list(csv.DictReader(file))


def belongs(row, config):
    """Whether a saved row is for this watch's search, whatever its dates.

    Rows saved before watches existed have no watch, so they count for any that matches.
    """
    return (row.get("watch") or config["watch"]) == config["watch"] and all(
        (row.get(key) or OLD_ROW.get(key)) == config[key]
        for key in ("origin", "destination", "currency", "adults", "children", "travel_class"))


def last_alerted_price(config):
    """Most recent price alerted on for this exact search and dates, or None."""
    last = None
    for row in read_rows(config["csv_path"]):
        if row.get("alerted") == "true" and belongs(row, config) \
                and all(row.get(k) == config[k] for k in ("outbound_date", "return_date")):
            last = float(row["price"])
    return last


def should_alert(price, target, last_alerted):
    return target is not None and price < target and (last_alerted is None or price < last_alerted)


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
    with CSV_LOCK:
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
                "target": "" if config["target"] is None else f"{config['target']:.12g}",
                **details,
                "limits": describe_limits(config),
                **{key: config[key] for key in ("watch", "adults", "children", "travel_class")},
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
    route = describe_route(config)
    body = (f"{route}, {dates}\nNow {config['currency']} {price:,.12g}, "
            f"below your target of {config['currency']} {config['target']:,.12g}.")
    if details:
        body += "\n" + describe_flight(details)
    notify(config["topic"], f"{route}, {describe(config)}: {config['currency']} {price:,.12g}", body)


def notify(topic, title, body):
    if not topic.startswith(("https://", "http://")):
        topic = "https://ntfy.sh/" + urllib.parse.quote(topic, safe="")
    headers = {"Title": title, "Priority": "high", "Tags": "airplane", "User-Agent": "flight-watch"}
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


def check_trip(config):
    price, details = cheapest(fetch_results(config), config)
    # With no ntfy topic yet, nothing is marked as alerted, so alerts start once there is one.
    alert = bool(config["topic"]) and should_alert(price, config["target"], last_alerted_price(config))

    failure = None
    if alert:
        try:
            send_alert(config, price, details)
        except FlightWatchError as error:
            failure = error

    # A failed alert is saved as not alerted, so the next run tries again.
    append_row(config, price, alert and failure is None, details)
    outcome = "alert failed" if failure else "alert sent" if alert else "no alert"
    print(f"{describe_route(config)}, {describe(config)}: "
          f"{config['currency']} {price:,.12g} ({outcome})")
    if failure:
        raise failure
