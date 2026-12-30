import os


def _f(name, default):
    return float(os.environ.get(name, default))


ORIGIN = os.environ.get("ORIGIN", "ATL").upper()
TZ = os.environ.get("TZ", "America/New_York")  # "today" is judged in the origin's time zone
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "gowild.db")

# Seconds between requests to Frontier (random in this range). Start slow; lower once stable.
MIN_GAP = _f("MIN_GAP", 6)
MAX_GAP = _f("MAX_GAP", 9)

# How often each (destination, date) is re-searched, in minutes.
DOMESTIC_TOMORROW_EVERY = _f("DOMESTIC_TOMORROW_EVERY", 60)
DOMESTIC_TODAY_EVERY = _f("DOMESTIC_TODAY_EVERY", 120)
INTL_NEAR_EVERY = _f("INTL_NEAR_EVERY", 120)   # international, 0-2 days out
INTL_FAR_EVERY = _f("INTL_FAR_EVERY", 360)     # international, 3-10 days out
# A search that showed "N Seats Left" on any GoWild flight is re-checked this often instead.
LOW_SEATS_EVERY = _f("LOW_SEATS_EVERY", 30)

DOMESTIC_DAYS_AHEAD = 1       # GoWild opens the day before for domestic (plus same day)
# Beyond that, select domestic flights sell GoWild with an Early Booking charge. Search them out
# to this many days ahead, re-checked every DOMESTIC_EARLY_EVERY minutes. 1 = off.
DOMESTIC_EARLY_DAYS = int(_f("DOMESTIC_EARLY_DAYS", 14))
DOMESTIC_EARLY_EVERY = _f("DOMESTIC_EARLY_EVERY", 480)
# International GoWild opens 10 days out; searching a bit further shows whether any open early.
INTERNATIONAL_DAYS_AHEAD = int(_f("INTERNATIONAL_DAYS_AHEAD", 14))
HORIZON_DAYS = max(DOMESTIC_DAYS_AHEAD, DOMESTIC_EARLY_DAYS, INTERNATIONAL_DAYS_AHEAD)

MARKETS_MAX_AGE_H = 24
SCHEDULE_MAX_AGE_D = 3

# Routes/dates with an active alert are re-searched at least this often (minutes).
ALERT_EVERY = _f("ALERT_EVERY", 20)

BLOCK_PAUSE_MIN = _f("BLOCK_PAUSE_MIN", 30)    # first pause after a block; doubles, capped
BLOCK_PAUSE_MAX_MIN = _f("BLOCK_PAUSE_MAX_MIN", 240)
