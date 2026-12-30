import logging
import os
from datetime import date, timedelta

import re
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import config
from .alerts import Alerts
from .db import DB
from .frontier import Client
from .poller import Poller

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

STATIC = os.path.join(os.path.dirname(__file__), "static")
db = DB()
alerts = Alerts(db)
poller = Poller(db, Client(), alerts)
app = FastAPI(title="GoWild Viewer")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.on_event("startup")
def _start():
    if os.environ.get("POLLER", "1") != "0":
        poller.start()


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/api/status")
def status():
    return poller.snapshot()


@app.get("/api/origins")
def origins():
    """Airports Frontier sells flights from, for the origin picker."""
    routes = db.routes() or {}
    rows = db.q("SELECT code, city, state, country FROM stations ORDER BY city")
    return {"origin": poller.origin, "origins": [r for r in rows if r["code"] in routes]}


@app.post("/api/origin")
def set_origin(code: str):
    try:
        poller.set_origin(code.upper())
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"origin": poller.origin}


@app.get("/api/dates")
def dates():
    """Dates in the window with how much of each has been searched and how much is open."""
    o = poller.origin
    rows = db.q(
        "SELECT date, COUNT(*) AS searched, SUM(n_open) AS n_open, MIN(fetched_at) AS oldest,"
        " MAX(fetched_at) AS newest FROM searches WHERE origin=? AND date>=? GROUP BY date ORDER BY date",
        (o, poller.today().isoformat()))
    return {"origin": o, "today": poller.today().isoformat(), "horizon": config.HORIZON_DAYS, "dates": rows}


@app.get("/api/flights")
def flights(date: str):
    o = poller.origin
    rows = db.q(
        "SELECT i.*, s.city AS dest_city, s.state AS dest_state, s.country AS dest_country,"
        " s.domestic AS dest_domestic, x.fetched_at AS checked_at"
        " FROM itins i JOIN stations s ON s.code=i.dest"
        " LEFT JOIN searches x ON x.origin=i.origin AND x.dest=i.dest AND x.date=i.date"
        " WHERE i.origin=? AND i.date=? AND i.gone=0 ORDER BY i.depart", (o, date))
    dests = db.q(
        "SELECT s.code, s.city, s.state, s.country, s.domestic, x.fetched_at, x.status, x.error,"
        " x.n_itins, x.n_open FROM stations s"
        " LEFT JOIN searches x ON x.dest=s.code AND x.origin=? AND x.date=?"
        " WHERE s.served=1 ORDER BY s.city", (o, date))
    _mark_early(o, rows)
    return {"origin": o, "date": date, "itins": rows, "destinations": dests}


# Normal (day-before window) GoWild prices by shape, used when the same flights haven't been
# seen inside the window: nonstop, connection <= 4 h layover, longer layover (2nd TSA fee).
_TIER_NONSTOP, _TIER_SHORT, _TIER_LONG = 15.41, 25.21, 30.81
_MIN_EARLY_FEE = 15.0


def _mark_early(origin, rows):
    """Flag domestic itineraries with a leg outside the day-before window and estimate the
    GoWild Early Booking charge = GoWild price - what the same trip costs inside the window."""
    cutoff = (poller.today() + timedelta(days=config.DOMESTIC_DAYS_AHEAD)).isoformat()
    normal = db.q(
        "SELECT i.dest, i.flights, i.stops, i.gw_price FROM itins i JOIN stations s ON s.code=i.dest"
        " WHERE i.origin=? AND i.date<=? AND i.gw_open=1 AND i.gone=0 AND s.domestic=1"
        " AND (substr(i.last_depart, 1, 10) <= ? OR (i.last_depart IS NULL AND i.stops=0))",
        (origin, cutoff, cutoff))
    by_flights = {(n["dest"], n["flights"]): n["gw_price"] for n in normal}
    nonstop = {}
    for n in normal:
        if n["stops"] == 0:
            nonstop[n["dest"]] = min(n["gw_price"], nonstop.get(n["dest"], 1e9))
    for r in rows:
        r.update(early=False, early_fee=None, base_price=None, base_exact=False)
        if not (r["dest_domestic"] and r["gw_open"] and r["gw_price"]):
            continue
        # Rows saved before last_depart was recorded: the final arrival date is a close proxy
        # until the next re-check fills it in.
        last = r.get("last_depart") or (r["arrive"] if r["stops"] else r["depart"])
        if last[:10] <= cutoff:
            continue
        base = by_flights.get((r["dest"], r["flights"]))
        r["base_exact"] = base is not None
        if base is None:
            if r["stops"] == 0:
                base = nonstop.get(r["dest"], _TIER_NONSTOP)
            else:
                base = _TIER_LONG if (r.get("layover_min") or 0) > 240 else _TIER_SHORT
        fee = round(r["gw_price"] - base, 2)
        # Observed Early Booking charges start around $23 per flight; a smaller gap is just a
        # tax difference (e.g. the $5.60 second TSA fee), i.e. a normal-priced fare.
        if fee >= _MIN_EARLY_FEE:
            r.update(early=True, base_price=base, early_fee=fee)


@app.get("/api/itin/{iid}")
def itin(iid: int):
    row = db.one("SELECT * FROM itins WHERE id=?", (iid,))
    if not row:
        raise HTTPException(404)
    row["history"] = db.q("SELECT * FROM snaps WHERE itin_id=? ORDER BY ts", (iid,))
    return row


@app.post("/api/refresh")
def refresh(dest: str, date: str):
    dest = dest.upper()
    if not db.one("SELECT 1 FROM stations WHERE code=? AND served=1", (dest,)):
        raise HTTPException(400, f"{poller.origin} doesn't sell {dest}")
    try:
        d = _parse_date(date)
    except ValueError:
        raise HTTPException(400, "bad date")
    poller.request_refresh(dest, d)
    return {"queued": True, "position": len(poller.urgent)}


def _parse_date(s):
    return date.fromisoformat(s)


# ---------------------------------------------------------------- alerts

class AlertIn(BaseModel):
    origin: str
    dest: str
    date: str
    depart_after: Optional[str] = None    # "HH:MM", local time at the origin
    depart_before: Optional[str] = None
    nonstop: bool = False
    max_price: Optional[float] = None
    on_open: bool = True
    on_drop: bool = True
    low_seats: Optional[int] = None       # alert when seats fall to this many or fewer (None = off)
    on_restock: bool = False              # alert when a low-seat flight goes back to "Available"


_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@app.get("/api/alerts")
def list_alerts():
    return {"alerts": alerts.list()}


def _validate_alert(a: AlertIn):
    a.origin, a.dest = a.origin.upper(), a.dest.upper()
    routes = db.routes() or {}
    if a.dest not in routes.get(a.origin, []):
        raise HTTPException(400, f"Frontier doesn't sell {a.origin} to {a.dest}")
    try:
        d = date.fromisoformat(a.date)
    except ValueError:
        raise HTTPException(400, "bad date")
    if d < poller.today():
        raise HTTPException(400, "that date has passed")
    for t in (a.depart_after, a.depart_before):
        if t and not _HHMM.match(t):
            raise HTTPException(400, "times must be HH:MM (24-hour)")
    if a.low_seats is not None and not 1 <= a.low_seats <= 3:
        raise HTTPException(400, "seat threshold must be 1-3: Frontier only shows a count for the last 3 seats")
    if a.depart_after and a.depart_before and a.depart_after > a.depart_before:
        raise HTTPException(400, "'departing after' must be earlier than 'departing before'")
    return d


@app.post("/api/alerts")
def create_alert(a: AlertIn):
    d = _validate_alert(a)
    aid = alerts.create(a.model_dump())
    poller.request_refresh(a.dest, d, origin=a.origin, front=True)   # first check right away
    return {"id": aid}


@app.put("/api/alerts/{aid}")
def update_alert(aid: int, a: AlertIn):
    if not alerts.get(aid):
        raise HTTPException(404)
    d = _validate_alert(a)
    alerts.update(aid, a.model_dump())
    poller.request_refresh(a.dest, d, origin=a.origin, front=True)
    return {"id": aid}


@app.post("/api/alerts/{aid}/active")
def toggle_alert(aid: int, active: bool):
    alerts.set_active(aid, active)
    return {"id": aid, "active": active}


@app.delete("/api/alerts/{aid}")
def delete_alert(aid: int):
    alerts.delete(aid)
    return {"deleted": aid}
