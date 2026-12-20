"""Offline tests: every network call is mocked. Run with: python3 -m unittest -v"""

import contextlib
import csv
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

import flight_watch


NO_LIMITS = {"max_minutes": None, "max_stops": None, "max_layover_minutes": None}


def option(price, minutes, *layovers, airline="Air Canada"):
    """A SerpApi flight option. Each layover is (airport, minutes)."""
    stops = [code for code, _ in layovers]
    airports = ["YYZ", *stops, "EDI"]
    return {
        "price": price, "total_duration": minutes,
        "flights": [{"airline": airline, "flight_number": f"AC {800 + i}",
                     "departure_airport": {"id": a, "time": "2027-04-30 18:30"},
                     "arrival_airport": {"id": b, "time": "2027-05-01 07:10"}}
                    for i, (a, b) in enumerate(zip(airports, airports[1:]))],
        "layovers": [{"id": code, "name": code, "duration": wait} for code, wait in layovers],
    }


class FlightWatchTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.csv_path = Path(folder.name) / "data" / "prices.csv"
        self.env = {
            "SERPAPI_KEY": "secret-key", "NTFY_TOPIC": "my-topic",
            "ORIGIN": "SFO", "DESTINATION": "NRT", "OUTBOUND_DATE": "2027-03-14",
            "TARGET_PRICE": "450", "PRICES_CSV": str(self.csv_path),
            "GITHUB_REPOSITORY": "Someone/flight-watch",
        }
        self.searches, self.alerts = [], []
        self.results, self.ntfy_error = {}, None
        patcher = mock.patch("urllib.request.urlopen", self.fake_urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sleep = mock.patch("time.sleep").start()
        self.addCleanup(mock.patch.stopall)

    def fake_urlopen(self, request, timeout=None):
        if isinstance(request, str):
            self.assertTrue(request.startswith("https://serpapi.com/search.json?"))
            params = dict(urllib.parse.parse_qsl(request.split("?", 1)[1]))
            self.searches.append(params)
            results = self.results(params) if callable(self.results) else self.results
            return io.BytesIO(json.dumps(results).encode())
        if self.ntfy_error:
            raise self.ntfy_error
        self.alerts.append(request)
        return io.BytesIO(b"{}")

    def check(self, price=None, **env):
        if price is not None:
            self.results = {"best_flights": [{"price": price}]}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            flight_watch.run({**self.env, **env})
        self.assertNotIn("secret-key", output.getvalue())
        self.assertNotIn("my-topic", output.getvalue())

    def rows(self):
        with self.csv_path.open(newline="") as file:
            return list(csv.DictReader(file))

    def alerted(self):
        return [row["price"] for row in self.rows() if row["alerted"] == "true"]

    def test_alerts_only_on_new_lows_below_target(self):
        for price in (520, 430, 440, 410):
            self.check(price)
        self.assertEqual([r["price"] for r in self.rows()], ["520", "430", "440", "410"])
        self.assertEqual(self.alerted(), ["430", "410"])
        self.assertEqual(len(self.alerts), 2)

    def test_no_alert_at_target_or_at_last_alerted_price(self):
        for price in (450, 430, 430):
            self.check(price)
        self.assertEqual(self.alerted(), ["430"])

    def test_other_dates_route_or_currency_start_fresh(self):
        self.check(400)
        self.check(440, OUTBOUND_DATE="2027-03-15")
        self.check(441, RETURN_DATE="2027-03-20")
        self.check(442, DESTINATION="HND")
        self.check(443, CURRENCY="eur")
        self.check(445)
        self.assertEqual(self.alerted(), ["400", "440", "441", "442", "443"])

    def test_one_way_and_round_trip_search(self):
        self.check(500)
        self.check(500, RETURN_DATE="2027-03-20")
        self.assertEqual(self.searches[0]["type"], "2")
        self.assertNotIn("return_date", self.searches[0])
        self.assertEqual(self.searches[1]["type"], "1")
        self.assertEqual(self.searches[1]["return_date"], "2027-03-20")
        self.assertEqual(self.searches[0]["currency"], "USD")
        self.assertEqual(self.searches[0]["engine"], "google_flights")

    def test_lowest_price_uses_all_three_sources(self):
        data = {"best_flights": [{"price": 300}, {}], "other_flights": [{"price": 200}],
                "price_insights": {"lowest_price": 100}}
        price = lambda: flight_watch.cheapest(data, NO_LIMITS)[0]
        self.assertEqual(price(), 100)
        del data["price_insights"]
        self.assertEqual(price(), 200)
        del data["other_flights"]
        self.assertEqual(price(), 300)

    def test_duration_limit_skips_long_flights(self):
        # The 16-hour flight is cheapest, so it was being reported before.
        self.results = {"best_flights": [option(980, 16 * 60, ("KEF", 420))],
                        "other_flights": [option(1077, 7 * 60 + 40), option(1050, 12 * 60, ("LHR", 150))],
                        "price_insights": {"lowest_price": 980}}
        self.check(MAX_DURATION_HOURS="13")
        row = self.rows()[0]
        self.assertEqual(row["price"], "1050")
        self.assertEqual((row["duration_min"], row["stops"], row["layovers"]), ("720", "1", "LHR 2h 30m"))
        self.assertEqual(row["limits"], "13h max")
        self.assertEqual(row["airline"], "Air Canada")
        self.assertEqual(row["flight_numbers"], "AC 800, AC 801")
        self.assertEqual((row["departs"], row["arrives"]), ("2027-04-30 18:30", "2027-05-01 07:10"))

    def test_stop_and_layover_limits(self):
        options = [option(900, 600, ("LHR", 60), ("DUB", 60)), option(950, 600, ("LHR", 400)),
                   option(1000, 600, ("KEF", 90)), option(1100, 460)]
        self.results = {"other_flights": options}
        self.check(MAX_STOPS="1", MAX_LAYOVER_HOURS="2", OUTBOUND_DATE="2027-04-30")
        self.check(MAX_STOPS="0", OUTBOUND_DATE="2027-05-01")
        self.assertEqual([r["price"] for r in self.rows()], ["1000", "1100"])
        self.assertEqual([r["limits"] for r in self.rows()], ["1 stop max, layovers 2h max", "nonstop"])

    def test_no_flight_within_limits_is_an_error(self):
        self.results = {"best_flights": [option(980, 16 * 60)]}
        with self.assertRaisesRegex(flight_watch.FlightWatchError, r"No flights within your limits \(13h max\)"):
            self.check(MAX_DURATION_HOURS="13")
        self.assertFalse(self.csv_path.exists())

    def test_alert_describes_the_flight(self):
        self.results = {"best_flights": [option(950, 12 * 60 + 5, ("LHR", 135))]}
        self.check(MAX_DURATION_HOURS="13", TARGET_PRICE="1000")
        body = self.alerts[0].data.decode()
        self.assertIn("Outbound: Air Canada AC 800, AC 801, leaves Apr 30 6:30 PM, "
                      "lands May 1 7:10 AM, 12h 05m, 1 stop, via LHR 2h 15m.", body)

    def test_old_csv_gets_the_new_columns(self):
        self.csv_path.parent.mkdir(parents=True)
        self.csv_path.write_text("checked_at,origin,destination,outbound_date,return_date,currency,"
                                 "price,alerted,target\n2026-12-18T02:09:30Z,SFO,NRT,2027-03-14,,USD,"
                                 "430,true,450\n")
        self.results = {"best_flights": [option(420, 600)]}
        self.check()
        rows = self.rows()
        self.assertEqual(list(rows[0]), flight_watch.FIELDS)
        self.assertEqual((rows[0]["price"], rows[0]["airline"]), ("430", ""))
        self.assertEqual((rows[1]["price"], rows[1]["alerted"]), ("420", "true"))

    def test_no_price_or_api_error_adds_no_row(self):
        for results in ({}, {"best_flights": [{"price": None}]}, {"error": "bad secret-key"}):
            self.results = results
            with self.assertRaises(flight_watch.FlightWatchError) as caught:
                self.check()
            self.assertNotIn("secret-key", str(caught.exception))
        self.assertFalse(self.csv_path.exists())

    def test_failed_alert_is_saved_and_retried(self):
        self.ntfy_error = urllib.error.URLError("my-topic is down")
        with self.assertRaises(flight_watch.FlightWatchError) as caught:
            self.check(430)
        self.assertNotIn("my-topic", str(caught.exception))
        self.assertEqual(self.rows()[0]["alerted"], "false")
        self.ntfy_error = None
        self.check(435)
        self.assertEqual(self.alerted(), ["435"])

    def test_notification_contents(self):
        self.check(430)
        alert = self.alerts[0]
        self.assertEqual(alert.full_url, "https://ntfy.sh/my-topic")
        self.assertEqual(alert.get_method(), "POST")
        self.assertEqual(alert.get_header("Title"), "SFO to NRT, Mar 14, one way: USD 430")
        self.assertEqual(alert.get_header("Priority"), "high")
        self.assertEqual(alert.get_header("Tags"), "airplane")
        self.assertEqual(alert.get_header("Click"), "https://someone.github.io/flight-watch/")

    def test_full_topic_url_and_page_url(self):
        self.check(430, NTFY_TOPIC="https://ntfy.example.com/t", PAGE_URL="https://example.com/")
        self.assertEqual(self.alerts[0].full_url, "https://ntfy.example.com/t")
        self.assertEqual(self.alerts[0].get_header("Click"), "https://example.com/")

    def test_round_trip_title(self):
        self.check(430, RETURN_DATE="2027-03-28")
        self.assertEqual(self.alerts[0].get_header("Title"), "SFO to NRT, Mar 14 to Mar 28: USD 430")

    def test_checks_every_date_pair_separately(self):
        dates = {"OUTBOUND_DATE": "2027-05-01, 2027-04-30", "RETURN_DATE": "2027-05-08,2027-05-09"}
        for prices in ({"05-01": 430, "04-30": 520}, {"05-01": 440, "04-30": 420}):
            self.results = lambda q: {"best_flights": [{"price": prices[q["outbound_date"][5:]]}]}
            self.check(**dates)
        pairs = [(q["outbound_date"], q["return_date"]) for q in self.searches[:4]]
        self.assertEqual(pairs, [("2027-04-30", "2027-05-08"), ("2027-04-30", "2027-05-09"),
                                 ("2027-05-01", "2027-05-08"), ("2027-05-01", "2027-05-09")])
        self.assertEqual(len(self.rows()), 8)
        # Each pair keeps its own alert history: May 1 alerted at 430 and stays quiet at 440.
        alerted = [(r["outbound_date"], r["return_date"], r["price"])
                   for r in self.rows() if r["alerted"] == "true"]
        self.assertEqual(alerted, [("2027-05-01", "2027-05-08", "430"), ("2027-05-01", "2027-05-09", "430"),
                                   ("2027-04-30", "2027-05-08", "420"), ("2027-04-30", "2027-05-09", "420")])

    def test_one_failed_pair_does_not_stop_the_others(self):
        self.results = lambda q: {} if q["outbound_date"] == "2027-04-30" else {"best_flights": [{"price": 430}]}
        with self.assertRaisesRegex(flight_watch.FlightWatchError, "Apr 30 to May 8: SerpApi returned no prices"):
            self.check(OUTBOUND_DATE="2027-04-30,2027-05-01", RETURN_DATE="2027-05-08")
        self.assertEqual([r["outbound_date"] for r in self.rows()], ["2027-05-01"])
        self.assertEqual(len(self.alerts), 1)

    def test_retries_when_google_returns_no_results(self):
        none = {"error": "Google Flights hasn't returned any results for this query."}
        answers = [none, none, {"best_flights": [{"price": 430}]}]
        self.results = lambda q: answers.pop(0)
        self.check()
        self.assertEqual([q.get("no_cache") for q in self.searches], [None, "true", "true"])
        self.assertEqual(self.sleep.call_args_list, [mock.call(10), mock.call(10)])
        self.assertEqual(self.alerted(), ["430"])

    def test_gives_up_after_two_retries(self):
        self.results = {"error": "Google Flights hasn't returned any results for this query."}
        with self.assertRaisesRegex(flight_watch.FlightWatchError, "hasn't returned any results"):
            self.check()
        self.assertEqual(len(self.searches), 3)
        self.assertFalse(self.csv_path.exists())

    def test_other_errors_are_not_retried(self):
        self.results = {"error": "Invalid API key."}
        with self.assertRaises(flight_watch.FlightWatchError):
            self.check()
        self.assertEqual(len(self.searches), 1)

    def test_skips_returns_before_departure(self):
        self.check(500, OUTBOUND_DATE="2027-05-01,2027-05-10", RETURN_DATE="2027-05-08")
        self.assertEqual([q["outbound_date"] for q in self.searches], ["2027-05-01"])

    def test_bad_config_is_named(self):
        for name, value in (("SERPAPI_KEY", ""), ("TARGET_PRICE", "nan"),
                            ("OUTBOUND_DATE", "14/03/2027"), ("OUTBOUND_DATE", " , "),
                            ("OUTBOUND_DATE", "2027-03-14,soon"), ("RETURN_DATE", "2027-03-01"),
                            ("MAX_DURATION_HOURS", "0"), ("MAX_DURATION_HOURS", "thirteen"),
                            ("MAX_STOPS", "1.5"), ("MAX_STOPS", "-1"), ("MAX_LAYOVER_HOURS", "inf")):
            with self.subTest(name), self.assertRaisesRegex(flight_watch.FlightWatchError, name):
                self.check(430, **{name: value})
        self.assertEqual(self.searches, [])


    def test_trip_file_replaces_the_variables(self):
        path = self.csv_path.parent.parent / "config.json"
        path.write_text(json.dumps({
            "origin": "YYZ", "destination": "EDI", "outbound_dates": ["2027-05-01", "2027-04-30"],
            "return_dates": ["2027-05-08"], "target_price": 1000, "max_duration_hours": None,
        }))
        env = flight_watch.with_trip_file({**self.env, "CONFIG_FILE": str(path),
                                           "MAX_DURATION_HOURS": "13"})
        self.check(900, **env)
        self.assertEqual([(q["departure_id"], q["arrival_id"], q["outbound_date"], q["return_date"])
                          for q in self.searches],
                         [("YYZ", "EDI", "2027-04-30", "2027-05-08"),
                          ("YYZ", "EDI", "2027-05-01", "2027-05-08")])
        self.assertEqual({r["limits"] for r in self.rows()}, {""})
        self.assertEqual(len(self.alerts), 2)

    def test_empty_return_dates_mean_one_way(self):
        path = self.csv_path.parent.parent / "config.json"
        path.write_text(json.dumps({"return_dates": []}))
        env = flight_watch.with_trip_file({**self.env, "CONFIG_FILE": str(path),
                                           "RETURN_DATE": "2027-03-20"})
        self.check(500, **env)
        self.assertNotIn("return_date", self.searches[0])

    def test_no_trip_file_keeps_the_variables(self):
        missing = str(self.csv_path.parent.parent / "none.json")
        self.assertEqual(flight_watch.with_trip_file({**self.env, "CONFIG_FILE": missing})["ORIGIN"],
                         "SFO")

    def test_broken_trip_file_is_named(self):
        path = self.csv_path.parent.parent / "config.json"
        for text in ("{oops", "[1, 2]"):
            path.write_text(text)
            with self.subTest(text), self.assertRaisesRegex(flight_watch.FlightWatchError, "config.json"):
                flight_watch.with_trip_file({**self.env, "CONFIG_FILE": str(path)})


    def test_trip_changed_notification(self):
        self.results = lambda q: {"best_flights": [{"price": 600 if q["outbound_date"] == "2027-03-15" else 650}]}
        self.check(OUTBOUND_DATE="2027-03-14,2027-03-15", TRIP_CHANGED="true")
        self.assertEqual(len(self.alerts), 1)
        note = self.alerts[0]
        self.assertEqual(note.get_header("Title"), "Trip changed: SFO to NRT")
        body = note.data.decode()
        self.assertIn("2 date pairs", body)
        self.assertIn("Cheapest now USD 600 (Mar 15, one way)", body)
        self.assertIn("below USD 450", body)

    def test_no_trip_changed_notification_on_scheduled_runs(self):
        self.check(600, TRIP_CHANGED="false")
        self.check(600)
        self.assertEqual(self.alerts, [])



class ChangeTripTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "config.json"
        self.path.write_text(json.dumps({
            "origin": "YYZ", "destination": "EDI", "outbound_dates": ["2099-04-30"],
            "return_dates": ["2099-05-08"], "target_price": 1000, "currency": "CAD",
            "max_duration_hours": 13, "max_stops": None, "max_layover_hours": None,
        }))
        self.env = {"CONFIG_FILE": str(self.path), "ORIGIN": "SFO"}

    def change(self, **answers):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            trip = flight_watch.change_trip({**self.env, **{f"NEW_{k}": v for k, v in answers.items()}})
        self.output = output.getvalue()
        self.assertEqual(json.loads(self.path.read_text()), trip)
        return trip

    def test_blank_answers_keep_the_trip(self):
        trip = self.change(ORIGIN="", DESTINATION="  ")
        self.assertEqual((trip["origin"], trip["outbound_dates"], trip["max_duration_hours"]),
                         ("YYZ", ["2099-04-30"], 13))

    def test_answers_replace_the_trip(self):
        trip = self.change(ORIGIN="yhm", DESTINATION="gla", OUTBOUND_DATE="2099-05-02, 2099-05-01",
                           RETURN_DATE="2099-05-10,2099-05-11", TARGET_PRICE="899.5",
                           CURRENCY="usd", MAX_STOPS="0", MAX_LAYOVER_HOURS="2.5")
        self.assertEqual(trip, {
            "origin": "YHM", "destination": "GLA", "outbound_dates": ["2099-05-01", "2099-05-02"],
            "return_dates": ["2099-05-10", "2099-05-11"], "target_price": 899.5, "currency": "USD",
            "max_duration_hours": 13, "max_stops": 0, "max_layover_hours": 2.5,
        })
        self.assertIn("Now watching YHM to GLA, leaving May 1 or May 2, returning May 10 or May 11", self.output)

    def test_none_clears_return_and_limits(self):
        trip = self.change(RETURN_DATE="none", MAX_DURATION_HOURS="NONE")
        self.assertEqual((trip["return_dates"], trip["max_duration_hours"]), ([], None))
        self.assertIn("one way", self.output)

    def test_starts_from_the_variables_without_a_file(self):
        self.path.unlink()
        trip = self.change(DESTINATION="NRT", OUTBOUND_DATE="2099-03-14", TARGET_PRICE="450")
        self.assertEqual((trip["origin"], trip["return_dates"], trip["currency"]), ("SFO", [], "USD"))

    def test_bad_answers_are_named_and_change_nothing(self):
        before = self.path.read_text()
        for name, value in (("ORIGIN", "YY"), ("ORIGIN", "none"), ("DESTINATION", "YYZ"),
                            ("DESTINATION", "ED1"), ("OUTBOUND_DATE", "2020-01-01"),
                            ("OUTBOUND_DATE", "next week"), ("TARGET_PRICE", "cheap"),
                            ("MAX_STOPS", "1.5"), ("RETURN_DATE", "2099-01-01")):
            with self.subTest(name=name, value=value), \
                    self.assertRaisesRegex(flight_watch.FlightWatchError, name.split("_")[0]):
                flight_watch.change_trip({**self.env, f"NEW_{name}": value})
        self.assertEqual(self.path.read_text(), before)


if __name__ == "__main__":
    unittest.main()
