# flight-watch

Checks the price of one flight route every 6 hours, keeps the history in
`data/prices.csv`, and emails you from your Gmail account when the price drops.
It can also send phone notifications through [ntfy](https://ntfy.sh). `index.html` charts the history on GitHub Pages.

You get an alert only when the price is below your target **and** lower than the
last price you were alerted about for the same route, dates and currency.

> This repo is public, so anyone can see your route, dates, target and price
> history. Keep the API key, email details and ntfy topic in
> secrets, never in a file here.

## Setup

### 1. Get a SerpApi key

Sign up at [serpapi.com](https://serpapi.com) and copy your API key. Four checks a
day use about 125 searches a month, so check that your plan covers that.

### 2. Make a Gmail app password

Gmail won't let a script log in with your normal password, so make an app
password just for this:

1. Turn on [2-Step Verification](https://myaccount.google.com/signinoptions/twosv)
   for your Google account, if it isn't on already.
2. Go to [App passwords](https://myaccount.google.com/apppasswords), name it
   `flight-watch` and create it.
3. Copy the 16-letter password Google shows. It appears only once.

Alerts are sent from your Gmail address, to yourself unless you set `EMAIL_TO`.
To stop it later, delete the app password on that same page.

### Optional: phone notifications with ntfy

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
| `EMAIL_ADDRESS` | Your Gmail address |
| `EMAIL_APP_PASSWORD` | The app password from step 2 |
| `EMAIL_TO` | Optional: who gets the alerts, comma separated (default: `EMAIL_ADDRESS`) |
| `NTFY_TOPIC` | Optional: your ntfy topic, or a full URL if you run your own ntfy server |

You need the two email secrets, `NTFY_TOPIC`, or both.

**Variables** tab:

| Name | Required | Example |
|---|---|---|
| `ORIGIN` | Yes | `SFO` |
| `DESTINATION` | Yes | `NRT` |
| `OUTBOUND_DATE` | Yes | `2027-03-14` |
| `TARGET_PRICE` | Yes | `450` |
| `RETURN_DATE` | No | `2027-03-28` (leave it out for one way) |
| `CURRENCY` | No | `EUR` (default `USD`) |
| `PAGE_URL` | No | Where tapping an alert goes (default: this repo's GitHub Pages site) |

Or use the GitHub CLI from this folder:

```sh
gh secret set SERPAPI_KEY           # each one asks for the value
gh secret set EMAIL_ADDRESS
gh secret set EMAIL_APP_PASSWORD
gh variable set ORIGIN --body SFO
gh variable set DESTINATION --body NRT
gh variable set OUTBOUND_DATE --body 2027-03-14
gh variable set TARGET_PRICE --body 450
```

### 4. Turn on GitHub Pages

Go to **Settings > Pages**, choose **Deploy from a branch**, then `main` and
`/ (root)`. The page will be at `https://<your-username>.github.io/flight-watch/`.

GitHub doesn't rebuild Pages when a workflow commits with its built-in token, so
the page reads the latest CSV straight from the repo. A new price can take about
5 minutes to show up.

### 5. Do a test run

Go to **Actions > flight-watch > Run workflow**, or run `gh workflow run flight-watch`.
When it finishes, there should be a new row in `data/prices.csv`.

To test the alert too, set `TARGET_PRICE` very high for one run. Then set it
back **and** delete that run's row from `data/prices.csv`. If you leave the row, you
won't get another alert until the price drops below the one in it.

## Run it locally

Needs Python 3.9 or later and nothing else.

```sh
export SERPAPI_KEY=your-key
export EMAIL_ADDRESS=you@gmail.com EMAIL_APP_PASSWORD=your-app-password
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
  page shows the latest route and dates.
- After your departure date, turn the workflow off under **Actions > flight-watch >
  ... > Disable workflow**. Otherwise its runs will start to fail.
- GitHub can start scheduled runs late when it's busy.
- If an alert fails to send, the run fails and GitHub emails you. The next run
  tries again if the price is still low.
