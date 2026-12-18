"""Offline tests: every network call is mocked. Run with: python3 -m unittest -v"""

import contextlib
import csv
import io
import json
import smtplib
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
        self.emails, self.logins, self.smtp_error = [], [], None
        patcher = mock.patch("smtplib.SMTP_SSL", self.fake_smtp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_smtp(self, host, port, timeout=None, context=None):
        test = self
        self.assertEqual((host, port), ("smtp.gmail.com", 465))

        class Server:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def login(self, user, password):
                if test.smtp_error:
                    raise test.smtp_error
                test.logins.append((user, password))

            def send_message(self, message):
                test.emails.append(message)

        return Server()

    def fake_urlopen(self, request, timeout=None):
        if isinstance(request, str):
            self.assertTrue(request.startswith("https://serpapi.com/search.json?"))
            self.searches.append(dict(urllib.parse.parse_qsl(request.split("?", 1)[1])))
            return io.BytesIO(json.dumps(self.results).encode())
        if self.ntfy_error:
            raise self.ntfy_error
        self.alerts.append(request)
        return io.BytesIO(b"{}")

    def email_env(self, **env):
        return {"NTFY_TOPIC": "", "EMAIL_ADDRESS": "me@gmail.com",
                "EMAIL_APP_PASSWORD": "abcd efgh ijkl mnop", **env}

    def check(self, price=None, **env):
        if price is not None:
            self.results = {"best_flights": [{"price": price}]}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            flight_watch.run({**self.env, **env})
        self.assertNotIn("secret-key", output.getvalue())
        self.assertNotIn("my-topic", output.getvalue())
        self.assertNotIn("abcd", output.getvalue())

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
        self.assertEqual(alert.get_header("Title"), "SFO to NRT: USD 430")
        self.assertEqual(alert.get_header("Priority"), "high")
        self.assertEqual(alert.get_header("Tags"), "airplane")
        self.assertEqual(alert.get_header("Click"), "https://someone.github.io/flight-watch/")

    def test_full_topic_url_and_page_url(self):
        self.check(430, NTFY_TOPIC="https://ntfy.example.com/t", PAGE_URL="https://example.com/")
        self.assertEqual(self.alerts[0].full_url, "https://ntfy.example.com/t")
        self.assertEqual(self.alerts[0].get_header("Click"), "https://example.com/")

    def test_email_alert(self):
        for price in (520, 430, 440, 410):
            self.check(price, **self.email_env())
        self.assertEqual(self.alerted(), ["430", "410"])
        self.assertEqual(self.alerts, [])
        self.assertEqual(self.logins[0], ("me@gmail.com", "abcdefghijklmnop"))
        email = self.emails[0]
        self.assertEqual(email["Subject"], "Price drop: SFO to NRT: USD 430")
        self.assertEqual(email["From"], "me@gmail.com")
        self.assertEqual(email["To"], "me@gmail.com")
        body = email.get_content()
        self.assertIn("below your target of USD 450", body)
        self.assertIn("https://someone.github.io/flight-watch/", body)

    def test_email_to_other_addresses(self):
        self.check(430, **self.email_env(EMAIL_TO="a@example.com, b@example.com"))
        self.assertEqual(self.emails[0]["To"], "a@example.com, b@example.com")

    def test_email_and_ntfy_together(self):
        self.check(430, **self.email_env(NTFY_TOPIC="my-topic"))
        self.assertEqual((len(self.emails), len(self.alerts)), (1, 1))

    def test_one_channel_failing_still_counts_as_alerted(self):
        self.ntfy_error = urllib.error.URLError("down")
        with self.assertRaisesRegex(flight_watch.FlightWatchError, "ntfy"):
            self.check(430, **self.email_env(NTFY_TOPIC="my-topic"))
        self.assertEqual(self.alerted(), ["430"])

    def test_gmail_login_failure_is_retried_without_leaking(self):
        self.smtp_error = smtplib.SMTPAuthenticationError(535, b"abcdefghijklmnop me@gmail.com")
        with self.assertRaisesRegex(flight_watch.FlightWatchError, "app password") as caught:
            self.check(430, **self.email_env())
        self.assertNotIn("abcd", str(caught.exception))
        self.assertNotIn("me@gmail.com", str(caught.exception))
        self.assertEqual(self.rows()[0]["alerted"], "false")
        self.smtp_error = None
        self.check(435, **self.email_env())
        self.assertEqual(self.alerted(), ["435"])

    def test_needs_somewhere_to_send_alerts(self):
        for env in ({"NTFY_TOPIC": ""}, self.email_env(EMAIL_APP_PASSWORD="")):
            with self.subTest(env), self.assertRaises(flight_watch.FlightWatchError):
                self.check(430, **env)
        self.assertEqual(self.searches, [])

    def test_bad_config_is_named(self):
        for name, value in (("SERPAPI_KEY", ""), ("TARGET_PRICE", "nan"),
                            ("OUTBOUND_DATE", "14/03/2027"), ("RETURN_DATE", "2027-03-01")):
            with self.subTest(name), self.assertRaisesRegex(flight_watch.FlightWatchError, name):
                self.check(430, **{name: value})
        self.assertEqual(self.searches, [])


if __name__ == "__main__":
    unittest.main()
