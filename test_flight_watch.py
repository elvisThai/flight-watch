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
        self.assertEqual(flight_watch.lowest_price(data), 100)
        del data["price_insights"]
        self.assertEqual(flight_watch.lowest_price(data), 200)
        del data["other_flights"]
        self.assertEqual(flight_watch.lowest_price(data), 300)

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
                            ("OUTBOUND_DATE", "2027-03-14,soon"), ("RETURN_DATE", "2027-03-01")):
            with self.subTest(name), self.assertRaisesRegex(flight_watch.FlightWatchError, name):
                self.check(430, **{name: value})
        self.assertEqual(self.searches, [])


if __name__ == "__main__":
    unittest.main()
