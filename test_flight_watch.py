"""Offline tests: every network call is mocked. Run with: python3 -m unittest -v"""

import contextlib
import csv
import http.client
import io
import json
import plistlib
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

import app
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
        self.watch = {"origins": ["SFO"], "destinations": ["NRT"],
                      "outbound_dates": ["2027-03-14"], "target": 450}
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

    def check(self, price=None, topic="my-topic", watch_id="w1", **settings):
        """Check every date pair of a watch, and raise what failed."""
        if price is not None:
            self.results = {"best_flights": [{"price": price}]}
        watch = {"id": watch_id, **flight_watch.parse_watch({**self.watch, **settings})}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            for pair in flight_watch.date_pairs(watch):
                flight_watch.check_trip(flight_watch.trip_config(
                    watch, *pair, "secret-key", topic, self.csv_path))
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
        self.check(440, outbound_dates=["2027-03-15"])
        self.check(441, return_dates=["2027-03-20"])
        self.check(442, destinations=["HND"])
        self.check(443, currency="eur")
        self.check(445)
        self.assertEqual(self.alerted(), ["400", "440", "441", "442", "443"])

    def test_one_way_and_round_trip_search(self):
        self.check(500)
        self.check(500, return_dates=["2027-03-20"])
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
        self.check(max_hours="13")
        row = self.rows()[0]
        self.assertEqual(row["price"], "1050")
        self.assertEqual((row["duration_min"], row["stops"], row["layovers"]), ("720", "1", "LHR 2h 30m"))
        self.assertEqual(row["limits"], "13h max")
        self.assertEqual(row["airline"], "Air Canada")
        self.assertEqual(row["route"], "YYZ-LHR-EDI")
        self.assertEqual(row["flight_numbers"], "AC 800, AC 801")
        self.assertEqual((row["departs"], row["arrives"]), ("2027-04-30 18:30", "2027-05-01 07:10"))

    def test_stop_and_layover_limits(self):
        options = [option(900, 600, ("LHR", 60), ("DUB", 60)), option(950, 600, ("LHR", 400)),
                   option(1000, 600, ("KEF", 90)), option(1100, 460)]
        self.results = {"other_flights": options}
        self.check(max_stops="1", max_layover_hours="2", outbound_dates=["2027-04-30"])
        self.check(max_stops="0", outbound_dates=["2027-05-01"])
        self.assertEqual([r["price"] for r in self.rows()], ["1000", "1100"])
        self.assertEqual([r["limits"] for r in self.rows()], ["1 stop max, layovers 2h max", "nonstop"])

    def test_no_flight_within_limits_is_an_error(self):
        self.results = {"best_flights": [option(980, 16 * 60)]}
        with self.assertRaisesRegex(flight_watch.FlightWatchError, r"No flights within your limits \(13h max\)"):
            self.check(max_hours="13")
        self.assertFalse(self.csv_path.exists())

    def test_alert_describes_the_flight(self):
        self.results = {"best_flights": [option(950, 12 * 60 + 5, ("LHR", 135))]}
        self.check(max_hours="13", target="1000")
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

    def test_full_topic_url(self):
        self.check(430, topic="https://ntfy.example.com/t")
        self.assertEqual(self.alerts[0].full_url, "https://ntfy.example.com/t")

    def test_round_trip_title(self):
        self.check(430, return_dates=["2027-03-28"])
        self.assertEqual(self.alerts[0].get_header("Title"), "SFO to NRT, Mar 14 to Mar 28: USD 430")

    def test_checks_every_date_pair_separately(self):
        dates = {"outbound_dates": ["2027-05-01", "2027-04-30"],
                 "return_dates": ["2027-05-08", "2027-05-09"]}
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
        self.check(500, outbound_dates=["2027-05-01", "2027-05-10"], return_dates=["2027-05-08"])
        self.assertEqual([q["outbound_date"] for q in self.searches], ["2027-05-01"])

    def test_bad_settings_are_explained(self):
        for key, value, message in (
                ("origins", [], "fly from"), ("destinations", ["Tokyo"], "To must"),
                ("destinations", ["SFO"], "both"), ("origins", "SFO", "list"),
                ("target", "nan", "Target"), ("target", 0, "Target"), ("currency", "dollars", "Currency"),
                ("outbound_dates", [], "departure date"), ("outbound_dates", ["14/03/2027"], "Departure"),
                ("outbound_dates", ["2027-02-30"], "Departure"), ("return_dates", ["2027-03-01"], "No return"),
                ("max_hours", 0, "Longest flight"), ("max_hours", "thirteen", "Longest flight"),
                ("max_stops", 1.5, "Most stops"), ("max_stops", -1, "Most stops"),
                ("max_layover_hours", "inf", "Longest layover"), ("adults", 0, "Adults"),
                ("children", 9, "Children"), ("travel_class", "coach", "Cabin"),
                ("interval_hours", 0.1, "Hours between"),
                ("outbound_dates", [f"2027-{m:02d}-{d:02d}" for m in (4, 5) for d in range(1, 29)], "56 date pairs")):
            with self.subTest(key=key, value=value), \
                    self.assertRaisesRegex(flight_watch.FlightWatchError, message):
                self.check(430, **{key: value})
        self.assertEqual(self.searches, [])

    def test_airports_passengers_and_cabin_are_searched(self):
        self.check(430, origins=["yyz", "YTZ"], adults=2, children=1, travel_class="business")
        search = self.searches[0]
        self.assertEqual((search["departure_id"], search["arrival_id"]), ("YYZ,YTZ", "NRT"))
        self.assertEqual((search["adults"], search["children"], search["travel_class"]), ("2", "1", "3"))
        self.assertEqual(self.alerts[0].get_header("Title"), "YYZ/YTZ to NRT, Mar 14, one way: USD 430")
        self.check(435, origins=["YYZ", "YTZ"], adults=1)
        self.assertEqual(self.alerted(), ["430", "435"])  # Other passengers, other history.

    def test_nights_limit_the_pairs(self):
        self.check(500, outbound_dates=["2027-05-01", "2027-05-03"],
                   return_dates=["2027-05-08", "2027-05-10"], min_nights=6, max_nights=7)
        self.assertEqual([(q["outbound_date"], q["return_date"]) for q in self.searches],
                         [("2027-05-01", "2027-05-08"), ("2027-05-03", "2027-05-10")])

    def test_watches_keep_separate_alert_history(self):
        self.check(400)
        self.check(420, watch_id="w2")
        self.check(410)
        self.assertEqual(self.alerted(), ["400", "420"])

    def test_no_target_or_topic_means_no_alert(self):
        self.check(430, target="")
        self.check(430, topic="")
        self.assertEqual([r["target"] for r in self.rows()], ["", "450"])
        self.assertEqual((self.alerted(), self.alerts), ([], []))
        self.check(430)  # Alerts start once there is a topic.
        self.assertEqual(self.alerted(), ["430"])


class AppTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for target, value in (("app.ROOT", self.root), ("app.date", mock.Mock(wraps=app.date))):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.set_today("2027-01-01")
        self.searches, self.failing = [], set()
        patcher = mock.patch("flight_watch.fetch_once", self.fake_fetch)
        patcher.start()
        self.addCleanup(patcher.stop)
        for stream in (contextlib.redirect_stdout, contextlib.redirect_stderr):
            quiet = stream(io.StringIO())
            quiet.__enter__()
            self.addCleanup(quiet.__exit__, None, None, None)
        self.app = app.App(self.root / "local")
        self.trip = {"origins": ["YYZ"], "destinations": ["EDI"], "currency": "CAD",
                     "outbound_dates": ["2027-04-30", "2027-05-01"], "return_dates": ["2027-05-08"]}

    def set_today(self, day):
        app.date.today.return_value = app.date.fromisoformat(day)

    def fake_fetch(self, config, fresh=False):
        self.searches.append(config["outbound_date"])
        if config["outbound_date"] in self.failing:
            raise flight_watch.FlightWatchError("SerpApi said no")
        return {"best_flights": [{"price": 1000 + len(self.searches)}]}

    def add(self, key="secret-key", **settings):
        if key:
            self.app.save_settings({"api_key": key})
        return self.app.save_watch({**self.trip, **settings})["id"]

    def test_checks_run_when_due(self):
        watch_id = self.add(interval_hours=6)
        self.app.check_due()
        self.app.check_due()
        self.assertEqual(self.searches, ["2027-04-30", "2027-05-01"])
        self.app.find(watch_id)["last_run"] -= 6 * 3600
        self.app.check_due()
        self.assertEqual(len(self.searches), 4)
        watch = self.app.state()["watches"][0]
        self.assertEqual((watch["best"]["price"], watch["checking"]), ("1003", False))
        self.assertEqual(len(self.app.history(watch_id)), 4)

    def test_no_searches_without_key_or_when_paused_or_past(self):
        watch_id = self.add(key="")
        self.app.check_due()
        self.app.pause_watch({"id": watch_id, "paused": True})
        self.app.save_settings({"api_key": "secret-key"})
        self.app.check_due()
        self.assertEqual(self.searches, [])
        self.app.pause_watch({"id": watch_id, "paused": False})
        self.set_today("2027-05-01")
        self.app.check_due()
        self.assertEqual(self.searches, ["2027-05-01"])
        self.set_today("2027-05-02")
        with self.assertRaisesRegex(flight_watch.FlightWatchError, "has passed"):
            self.app.request_check({"id": watch_id})

    def test_one_failed_pair_does_not_stop_the_others(self):
        self.failing = {"2027-04-30"}
        watch_id = self.add()
        self.app.check_due()
        self.assertEqual(self.app.find(watch_id)["errors"], ["Apr 30 to May 8: SerpApi said no"])
        self.assertEqual([r["outbound_date"] for r in self.app.history(watch_id)], ["2027-05-01"])
        self.app.check_due()
        self.assertEqual(len(self.searches), 2)  # A failure waits for the next check too.
        self.failing = set()
        self.app.save_settings({"api_key": "new-key"})
        self.app.check_due()
        self.assertEqual((len(self.searches), self.app.find(watch_id)["errors"]), (4, []))

    def test_only_search_edits_trigger_a_new_check(self):
        watch_id = self.add()
        self.app.check_due()
        self.add(id=watch_id, name="Scotland", target=900)
        self.app.check_due()
        self.assertEqual(len(self.searches), 2)
        self.add(id=watch_id, outbound_dates=["2027-05-02"])
        self.app.check_due()
        self.assertEqual(self.searches[2:], ["2027-05-02"])
        self.assertEqual(len(self.app.settings["watches"]), 1)

    def test_check_now_and_delete(self):
        watch_id = self.add()
        self.app.check_due()
        self.app.request_check({"id": watch_id})
        self.app.check_due()
        self.assertEqual(len(self.searches), 4)
        self.app.request_check({"id": watch_id})
        self.app.delete_watch({"id": watch_id})
        self.app.check_due()
        self.assertEqual((len(self.searches), self.app.state()["watches"]), (4, []))

    def test_settings_survive_a_restart(self):
        watch_id = self.add()
        self.app.check_due()
        again = app.App(self.root / "local")
        again.check_due()
        self.assertEqual(len(self.searches), 2)
        self.assertEqual(again.find(watch_id)["origins"], ["YYZ"])

    def test_reads_history_saved_before_the_newer_columns(self):
        (self.root / "fresh").mkdir()
        (self.root / "fresh" / "prices.csv").write_text(
            "checked_at,origin,destination,outbound_date,return_date,currency,price,alerted,target\n"
            "2026-12-18T02:09:30Z,YYZ,EDI,2027-04-30,2027-05-08,CAD,1078,false,1000\n")
        self.app = app.App(self.root / "fresh")
        self.assertEqual([r["price"] for r in self.app.history(self.add())], ["1078"])
        self.assertEqual(self.app.history(self.add(adults=2)), [])

    def start_at_login(self, root, returncode=0):
        """Run start_at_login on a pretend Mac. Returns the launchctl calls."""
        calls = []

        def launchctl(command, **_):
            calls.append(command[1])
            code = returncode if command[1] == "bootstrap" else 1  # Nothing is running yet.
            return mock.Mock(returncode=code, stderr="nope")

        with mock.patch("app.sys.platform", "darwin"), mock.patch("app.ROOT", root), \
                mock.patch("app.Path.home", return_value=self.root), \
                mock.patch("app.subprocess.run", launchctl), \
                mock.patch("app.socket.socket") as probe:
            # Free before the app starts, answering after.
            probe.return_value.__enter__.return_value.connect_ex.side_effect = [1, 0]
            app.start_at_login(8000)
        return calls

    def test_start_at_login(self):
        folder = self.root / "flight-watch"
        folder.mkdir()
        self.assertEqual(self.start_at_login(folder), ["bootout", "print", "bootstrap"])
        plist = self.root / "Library" / "LaunchAgents" / "local.flight-watch.plist"
        item = plistlib.loads(plist.read_bytes())
        self.assertTrue(item["RunAtLoad"])
        # Restarted after a crash only, and at most once a minute.
        self.assertEqual(item["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(item["ThrottleInterval"], 60)
        self.assertEqual(item["ProgramArguments"][1:],
                         [str(folder / "app.py"), "--no-browser", "--port", "8000"])
        with self.assertRaisesRegex(flight_watch.FlightWatchError, "nope"):
            self.start_at_login(folder, returncode=5)
        self.assertFalse(plist.exists())
        with self.assertRaisesRegex(flight_watch.FlightWatchError, "Documents folder"):
            self.start_at_login(self.root / "Documents" / "flight-watch")

    def test_server(self):
        server = app.make_server(self.app, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        def ask(method, path, data=None, **headers):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request(method, path, None if data is None else json.dumps(data),
                               {"Host": f"localhost:{port}", "Content-Type": "application/json",
                                **{k.replace("_", "-"): v for k, v in headers.items()}})
            response = connection.getresponse()
            body = response.read()
            connection.close()
            return response.status, body

        self.assertEqual(ask("POST", "/api/settings", {"api_key": "secret-key", "topic": "t"})[0], 200)
        status, body = ask("POST", "/api/watch", self.trip)
        self.assertEqual(status, 200)
        status, body = ask("GET", "/api/state")
        self.assertNotIn(b"secret-key", body)
        self.assertTrue(json.loads(body)["has_key"])
        self.assertEqual(json.loads(ask("GET", f"/api/history?id={json.loads(body)['watches'][0]['id']}")[1]), [])
        status, body = ask("POST", "/api/watch", {**self.trip, "origins": []})
        self.assertEqual((status, "fly from" in json.loads(body)["error"]), (400, True))
        self.assertEqual(ask("POST", "/api/watch", [1])[0], 400)
        self.assertEqual(ask("GET", "/local/settings.json")[0], 404)
        # Other websites can't read or change anything.
        self.assertEqual(ask("GET", "/api/state", Host="evil.example")[0], 403)
        self.assertEqual(ask("POST", "/api/check", {}, Origin="https://evil.example")[0], 403)
        self.assertEqual(ask("POST", "/api/check", {}, Content_Type="text/plain")[0], 403)


if __name__ == "__main__":
    unittest.main()
