# flight-watch

Tracks flight prices from your own computer. Pick airports, dates and a target price in
a page in your browser. It checks Google Flights on a schedule, charts the history and
can send an alert to your phone when the price drops.

Nothing is deployed and there's no account to make here. Your key, trips and prices stay
in the `local/` folder on your computer, which git ignores.

## Start it

You need [Python](https://www.python.org/downloads/) 3.9 or later and nothing else.

```sh
git clone https://github.com/elvisThai/flight-watch.git
```

```sh
cd flight-watch
```

```sh
python3 app.py
```

On Windows, use `py app.py`. The page opens at <http://localhost:8000>. Then:

1. **Add a SerpApi key.** Sign up at [serpapi.com](https://serpapi.com), copy your key
   and paste it under **Settings**. The free plan has 250 searches a month.
2. **Add a trip.** The first check starts right away.
3. **Get alerts on your phone (optional).** Install [ntfy](https://ntfy.sh). Under
   **Settings**, make up a topic, subscribe to the same topic in the app and send a test
   alert.

Prices are checked only while `app.py` is running and the computer is awake. If a check
was missed, it runs once the app is back.

### Start by itself on a Mac

Keep the `flight-watch` folder in your home folder, not in Desktop, Documents or Downloads,
because macOS blocks background apps from reading those. Stop the app if it's open, then
run this once from the folder:

```sh
python3 app.py --start-at-login
```

It runs in the background from then on, with no window to keep open, and starts again
whenever you log in. Its messages go to `local/app.log`. To undo it:

```sh
python3 app.py --stop-at-login
```

If checks fail with "Could not read from SerpApi (URLError)" and you installed Python from
python.org, open **Applications > Python** and run **Install Certificates.command** once.

## What you can set for each trip

| Setting | Notes |
|---|---|
| From, To | One or more airports each, searched together for the cheapest |
| Departure dates | Single dates or a range |
| Return dates | Same, or none for one way |
| Fewest and most nights | Skips date pairs that make the trip too short or too long |
| Alert me below | Leave empty to track the price without alerts |
| Currency | Any 3-letter code Google Flights supports |
| Passengers and cabin | Adults, children, economy to first |
| Flight limits | Longest flight, most stops, longest layover (outbound flight only) |
| Check every | 3 hours to a week |

Every pair of departure and return dates is one search per check, so many dates use up
searches quickly. The form shows how many a month your trips will use.

## Good to know

- You get an alert only when the price is below your target **and** lower than the last
  price you were alerted about for the same trip and dates.
- For a round trip, the price is for the whole trip. Google returns the outbound flights,
  each priced with its cheapest return, so the flight shown and the limits are for the
  outbound flight.
- Anyone who knows your ntfy topic can read your alerts, so use a hard-to-guess name.
- Your key is stored unencrypted in `local/settings.json`. Don't share that file.
- To move to another computer, copy the `local/` folder.
- `data/prices.csv` is the history from when this ran on GitHub Actions. A new install
  starts with a copy of it, and you only see it if you add the same trip.

## Other ways to run it

Use another port, or don't open the browser:

```sh
python3 app.py --port 8080 --no-browser
```

Check whatever is due and exit, for cron or Task Scheduler. Run it hourly, and not while
the app is open:

```sh
python3 app.py --once
```

Run the tests, which make no real searches:

```sh
python3 -m unittest -v
```

Airport names come from [OurAirports](https://ourairports.com/data/) (public domain).
