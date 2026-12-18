# flight-watch

**Price chart:** https://elvisthai.github.io/flight-watch/

Checks the price of a flight route twice a day, keeps the history in
`data/prices.csv`, and sends a phone notification through [ntfy](https://ntfy.sh)
when the price drops. `index.html` charts the history on GitHub Pages.

You get an alert only when the price is below your target **and** lower than the
last price you were alerted about for the same route, dates and currency.

You can give several departure and return dates. Every pair of them is checked and
alerted on separately, and each pair gets its own line on the chart.

> This repo is public, so anyone can see your route, dates, target and price
> history. Keep the API key and ntfy topic in secrets, never in a file here.

## Setup

### 1. Get a SerpApi key

Sign up at [serpapi.com](https://serpapi.com) and copy your API key. Each date
pair uses one search per check, and it checks twice a day. That's about 60 searches
a month per date pair, so 4 pairs use about 240. The free plan allows 250 a month,
which leaves little room for manual test runs.

### 2. Set up the ntfy app

1. Install ntfy for [Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy)
   or [iPhone](https://apps.apple.com/app/ntfy/id1625396347).
2. Subscribe to a topic with a long, hard-to-guess name, such as `flights-` plus
   random characters. Anyone who knows the name can read and send messages on it.

### 3. Add secrets and variables

In the repo, go to **Settings > Secrets and variables > Actions**.

**Secrets** tab:

| Name | Value |
|---|---|
| `SERPAPI_KEY` | Your SerpApi key |
| `NTFY_TOPIC` | Your topic name, or a full URL if you run your own ntfy server |

**Variables** tab:

| Name | Required | Example |
|---|---|---|
| `ORIGIN` | Yes | `SFO` |
| `DESTINATION` | Yes | `NRT` |
| `OUTBOUND_DATE` | Yes | `2027-04-30`, or several: `2027-04-30,2027-05-01` |
| `TARGET_PRICE` | Yes | `450` |
| `RETURN_DATE` | No | `2027-05-08,2027-05-09` (leave it out for one way) |
| `CURRENCY` | No | `EUR` (default `USD`) |
| `PAGE_URL` | No | Where tapping an alert goes (default: this repo's GitHub Pages site) |

Or use the GitHub CLI from this folder:

```sh
gh secret set SERPAPI_KEY      # asks for the value
gh secret set NTFY_TOPIC
gh variable set ORIGIN --body SFO
gh variable set DESTINATION --body NRT
gh variable set OUTBOUND_DATE --body 2027-03-14
gh variable set TARGET_PRICE --body 450
```

### 4. Turn on GitHub Pages

Go to **Settings > Pages**, choose **Deploy from a branch**, then `main` and
`/ (root)`. The page will be at `https://<your-username>.github.io/flight-watch/`
(this one is at https://elvisthai.github.io/flight-watch/).

GitHub doesn't rebuild Pages when a workflow commits with its built-in token, so
the page reads the latest CSV straight from the repo. A new price can take about
5 minutes to show up.

### 5. Do a test run

Go to **Actions > flight-watch > Run workflow**, or run `gh workflow run flight-watch`.
When it finishes, there should be a new row in `data/prices.csv`.

To test the notification too, set `TARGET_PRICE` very high for one run. Then set it
back **and** delete that run's row from `data/prices.csv`. If you leave the row, you
won't get another alert until the price drops below the one in it.

## Run it locally

Needs Python 3.9 or later and nothing else.

```sh
export SERPAPI_KEY=your-key
export NTFY_TOPIC=your-topic
export ORIGIN=SFO DESTINATION=NRT OUTBOUND_DATE=2027-03-14 TARGET_PRICE=450
export PRICES_CSV=/tmp/prices.csv   # optional: keeps test rows out of data/prices.csv
python3 flight_watch.py
```

See the page, then open <http://localhost:8000>:

```sh
python3 -m http.server
```

Run the tests, which make no network calls:

```sh
python3 -m unittest -v
```

## Good to know

- To watch another trip, change the variables. Old rows stay in the CSV, and the
  page shows the date pairs from the latest check, up to 4 of them.
- The schedule is in `.github/workflows/flight-watch.yml`. Checking more often uses
  more searches.
- After your departure date, turn the workflow off under **Actions > flight-watch >
  ... > Disable workflow**. Otherwise its runs will start to fail.
- GitHub can start scheduled runs late when it's busy.
