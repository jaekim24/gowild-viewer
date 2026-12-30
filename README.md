# GoWild Viewer

Polls flyfrontier.com around the clock for Frontier GoWild availability out of one airport (ATL by default)
and shows every GoWild-open itinerary with its price, seats left, and change history.
Switch the airport with the picker in the page header; the choice is saved, and data already collected
for other airports is kept. `ORIGIN` in docker-compose.yml only sets the airport on first run.

```bash
docker compose up -d --build      # UI at http://localhost:8787  (PORT=xxxx to change)
docker compose logs -f            # watch the poller
```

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
- `app/db.py` SQLite schema and change tracking
- `app/main.py` FastAPI API + starts the poller
- `app/static/index.html` UI

Unofficial and read-only. Automated access is likely against Frontier's terms; keep the pace slow.
