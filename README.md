# GoWild Viewer

See which Frontier Airlines flights have GoWild seats open from your airport, with the price, seats left,
and how each one has changed over time. It runs on your own computer, and you use it in your web browser.

It only looks up flights. It doesn't book anything and never asks for your Frontier login.

> **Unofficial.** Not connected to Frontier Airlines. Automated access is likely against Frontier's terms, so
> use it at your own risk and keep the request pace slow. Always confirm on flyfrontier.com before you plan
> around a flight.

## Get it running

No coding needed. You need a Windows, Mac, or Linux computer (not a phone) and an internet connection.

### 1. Install Docker

Docker is a free program that runs the app and everything it needs.

- **Windows or Mac:** install [Docker Desktop](https://www.docker.com/products/docker-desktop/), then open it.
  Accept any setup prompts, restart if asked, and wait until it says the engine is running.
- **Linux:** install [Docker Engine](https://docs.docker.com/engine/install/), which includes Docker Compose.
  If you get "permission denied" later, put `sudo` in front of the `docker` commands.

### 2. Download this app

1. [Download the ZIP file](https://github.com/jaekim24/gowild-viewer/archive/refs/heads/main.zip).
2. Unzip it (Windows: right-click it and choose **Extract All**; Mac: double-click it).
3. Find the folder that contains `docker-compose.yml`. It's usually called `gowild-viewer-main`, and it may be
   inside another folder with the same name.

### 3. Open a terminal in that folder

- **Windows:** open the folder in File Explorer, click the address bar, type `powershell`, and press Enter.
- **Mac:** open the **Terminal** app, type `cd` and a space, drag the folder onto the window, and press Return.
- **Linux:** right-click inside the folder and choose **Open in Terminal**, or `cd` to it.

### 4. Start it

Type this and press Enter:

```
docker compose up -d --build
```

The first time takes a few minutes. It's ready when you get your prompt back with no error.

### 5. Open it

Go to **<http://localhost:8787>** in your web browser.

- **Give it time.** The list starts empty. The app checks one route at a time to go easy on Frontier's site, so
  the first flights take a few minutes and a full airport can take several hours.
- **Pick your airport** at the top of the page. It starts on Atlanta (ATL). The list of airports appears after
  the first minute or so, and your choice is remembered.
- **In a hurry?** Open **By destination** and click **Refresh** next to a city to move it to the front.

## Everyday use

Run these in the same folder as before (step 3).

| I want to... | Type this |
|---|---|
| Stop it | `docker compose down` |
| Start it again | `docker compose up -d` |
| See what it's doing | `docker compose logs -f` (press Ctrl+C to leave) |
| Restart after changing settings | `docker compose up -d` |
| Remove it **and delete its saved data** | `docker compose down -v` |

It only checks flights while your computer is awake and Docker is running. After a reboot it starts again once
Docker does.

**To update:** download the ZIP again, unzip it over the old folder, and run `docker compose up -d --build`.
Your saved data is kept, but any changes you made to `docker-compose.yml` are replaced. Keep the folder name the
same, because Docker uses it to find your data.

## If something goes wrong

| What you see | What to do |
|---|---|
| `docker` is not recognized / command not found | Install Docker (step 1), then close the terminal and open a new one. |
| Cannot connect to the Docker daemon | Docker isn't running. Open Docker Desktop and wait for it to finish starting. |
| `no configuration file provided` | The terminal is in the wrong folder. Repeat step 3 in the folder that contains `docker-compose.yml`. |
| `port is already allocated` or `address already in use` | Another program uses 8787. In `docker-compose.yml`, change `8787` to `8788`, run `docker compose up -d`, and open <http://localhost:8788>. |
| The page won't open | Wait 30 seconds and reload. If it still fails, run `docker compose logs` and look for an error. |
| "Paused by Frontier rate limit" | Frontier is blocking requests for now. Leave it running; it waits 30 minutes to 4 hours and tries again. |

Still stuck? [Open an issue](https://github.com/jaekim24/gowild-viewer/issues) with the error message and whether
you're on Windows, Mac, or Linux.

## Settings (optional)

The defaults work as they are. To change one, open `docker-compose.yml` in a text editor such as Notepad, edit the
value, save, and run `docker compose up -d`.

- `TZ`: your airport's time zone, such as `America/Denver`. It decides when "today" starts, so change it if you
  aren't in US Eastern time. Use a name from the
  [time zone list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones).
- `MIN_GAP` / `MAX_GAP`: seconds between requests. Lower values make a block more likely.
- `ORIGIN`: the airport used the very first time it runs. After that, use the picker on the page.

**Privacy:** the page has no password, and other devices on your network may be able to open it. To limit it to
your own computer, change the `ports` line to `"127.0.0.1:8787:8080"`. Don't expose it to the internet.

### Alert messages need extra setup

You can create alerts on the **Alerts** tab, but **messages aren't sent out of the box**. The app hands them to a
separate notification service that isn't included here; everything else works without it. The page mentions a
"Frontier Alerts" Signal group, which is the author's own setup.

If you're comfortable with code, point `NOTIFY_URL` at your own service. Each alert is sent as a JSON `POST` to
`NOTIFY_URL/notify` with `to` (set by `NOTIFY_CHANNEL`), `source`, `title`, `message`, `priority`, `tags`, and `link`.

## How it works

| Frontier source | Used for |
|---|---|
| `booking.flyfrontier.com/Resource/GetMarkets` | Stations and every city pair sold (refreshed daily) |
| `booking.flyfrontier.com/Flight/RetrieveSchedule` | Days each route doesn't operate (refreshed every 3 days) |
| `booking.flyfrontier.com/Flight/InternalSelect` | Flight-select page; its embedded `FlightData` JSON has `isGoWildFareEnabled`, `goWildFare`, `goWildFareSeatsRemaining`, `standardFare` per itinerary |

- **Window:** domestic = today + tomorrow at the normal GoWild price; international = today .. +14 days
  (`INTERNATIONAL_DAYS_AHEAD`; GoWild normally opens 10 days out).
- **Early Booking:** select domestic flights also sell GoWild further out for an extra Early Booking charge
  (observed $23.57-$83.58, varies by flight). The poller searches domestic 2-14 days out every 8 h
  (`DOMESTIC_EARLY_DAYS`, `DOMESTIC_EARLY_EVERY`). The UI tags these "early +$X", where X = GoWild price minus
  the same flights' day-before price (or the usual tier - $15.41 nonstop, $25.21 / $30.81 one-stop - when
  those flights haven't been seen in the window; shown with ≈). Connections whose 2nd flight departs outside
  the window carry the charge too (e.g. $114.39 = $30.81 + $83.58 on overnight connections).
- **Re-check intervals** (minutes, set in `docker-compose.yml`): domestic tomorrow 60, domestic today 120,
  international 0-2 days out 120, 3-10 days out 360, domestic early-booking dates 480. Any search that showed "N Seats Left" on a GoWild flight
  is re-checked every 30. The UI's **Refresh** button jumps a destination to the front of the queue.
- **Pacing:** one request at a time, `MIN_GAP`-`MAX_GAP` seconds apart (default 6-9 s). Frontier's bot protection
  blocks bursts; on a block (403/406/429/captcha) the poller pauses 30 min, doubling up to 4 h.
- **Storage:** SQLite in the `gowild-data` volume. `itins` holds the latest state; `snaps` gets a row only when
  an itinerary's GoWild status, price, seats text or regular fare changes. Past dates are pruned after 14 days.

## Code

- `app/frontier.py` Frontier client (curl_cffi with a Chrome fingerprint)
- `app/poller.py` scheduler loop, tiers, block handling
- `app/alerts.py` saved alerts and notifications
- `app/db.py` SQLite schema and change tracking
- `app/main.py` FastAPI API + starts the poller
- `app/static/index.html` UI

## License

[MIT-NC](LICENSE): the MIT license with a non-commercial restriction. You can use, change, and share this for free,
but not sell it or use it commercially without permission.
