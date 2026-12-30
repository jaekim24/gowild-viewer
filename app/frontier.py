"""Read-only client for booking.flyfrontier.com.

  GetMarkets        every Frontier station and every city pair it sells
  RetrieveSchedule  per-route calendar: dates with no service, last bookable date
  InternalSelect    flight-select page; its embedded FlightData JSON carries each
                    itinerary's GoWild fare, whether GoWild is open, and seats-left text

The site sits behind DataDome bot protection, which tolerates one steady visitor but
blocks bursts. So: one Chrome-fingerprinted session, one request at a time, paced.
"""
import html
import json
import random
import re
import threading
import time
import urllib.parse
from datetime import date, datetime

from curl_cffi import requests as cffi

from . import config

BASE = "https://booking.flyfrontier.com"
DOMESTIC_COUNTRIES = {"US", "PR", "VI"}
_FLIGHTDATA_RE = re.compile(r"FlightData\s*=\s*'(.*?)';", re.S)
_SEATS_RE = re.compile(r"(\d+)")


class FrontierError(Exception):
    """Frontier refused or returned something unreadable. `blocked` = bot wall / rate limit."""

    def __init__(self, msg, status=None, blocked=False):
        super().__init__(msg)
        self.status = status
        self.blocked = blocked


class Client:
    def __init__(self, min_gap=config.MIN_GAP, max_gap=config.MAX_GAP):
        self.min_gap = min_gap
        self.max_gap = max_gap
        self._lock = threading.Lock()
        self._last = 0.0
        self._session = None
        self.requests_made = 0

    def _new_session(self):
        s = cffi.Session(impersonate="chrome")
        s.headers.update({"Accept-Language": "en-US,en;q=0.9"})
        return s

    def reset_session(self):
        """Drop cookies; used after a block so the next attempt starts clean."""
        with self._lock:
            self._session = None

    def _get(self, url, timeout=40):
        with self._lock:
            wait = self._last + random.uniform(self.min_gap, self.max_gap) - time.time()
            if wait > 0:
                time.sleep(wait)
            if self._session is None:
                self._session = self._new_session()
            try:
                r = self._session.get(url, timeout=timeout, allow_redirects=True)
            except Exception as e:
                raise FrontierError(f"network error: {e}") from None
            finally:
                self._last = time.time()
                self.requests_made += 1
        if r.status_code != 200:
            body = (r.text or "")[:2000].lower()
            blocked = r.status_code in (403, 405, 406, 429) or "captcha" in body or "datadome" in body
            raise FrontierError(f"HTTP {r.status_code}", r.status_code, blocked)
        return r.text

    # ------------------------------------------------------------ markets

    def get_markets(self):
        """-> (stations: {code: {...}}, routes: {from: [to, ...]})"""
        raw = json.loads(self._get(BASE + "/Resource/GetMarkets").lstrip("﻿"))
        stations = {
            m["stationCode"]: {
                "code": m["stationCode"],
                "city": m["stationName"],
                "state": m.get("stateCode") or "",
                "country": m["countryCode"],
                "country_name": m.get("countryHeader") or "",
                "domestic": m["countryCode"] in DOMESTIC_COUNTRIES,
            }
            for m in raw["marketDetails"]
        }
        routes = {r["fromStation"]: sorted(r["toStations"]) for r in raw["markets"]}
        return stations, routes

    # ------------------------------------------------------------ schedule

    def get_schedule(self, origin, dest):
        """-> (disabled_dates: list[iso], last_date: iso | None)"""
        q = urllib.parse.urlencode({"calendarSelectableDays.Origin": origin,
                                    "calendarSelectableDays.Destination": dest})
        body = self._get(f"{BASE}/Flight/RetrieveSchedule?{q}", timeout=20)
        try:
            cal = json.loads(body)["calendarSelectableDays"]
        except (ValueError, KeyError, TypeError):
            raise FrontierError("unreadable schedule response", blocked="captcha" in body.lower()) from None
        disabled = []
        for s in cal.get("disabledDates") or []:
            try:
                disabled.append(datetime.strptime(s, "%m/%d/%Y").date().isoformat())
            except ValueError:
                pass
        lad = cal.get("lastAvailableDate") or ""
        last = lad[:10] if lad and not lad.startswith("0001") else None
        return disabled, last

    # ------------------------------------------------------------ flights

    def search(self, origin, dest, d: date):
        """All one-way itineraries Frontier lists for origin->dest on d, normalized."""
        page = self._get(search_url_for(origin, dest, d))
        m = _FLIGHTDATA_RE.search(page)
        if not m:
            raise FrontierError("no FlightData on select page", blocked="captcha" in page.lower())
        try:
            data = json.loads(html.unescape(m.group(1)))
        except ValueError:
            raise FrontierError("FlightData was not valid JSON") from None

        itins = []
        for j in data.get("journeys") or []:
            if j.get("isReturnTrip"):
                continue
            for f in j.get("flights") or []:
                legs = f.get("legs") or []
                if not legs:
                    continue
                carriers = {l.get("carrierCode") or "F9" for l in legs}
                gw_open = bool(f.get("isGoWildFareEnabled")) and _price(f.get("goWildFare")) is not None
                itins.append({
                    "flights": "+".join(str(l.get("flightNumber")) for l in legs),
                    "depart": legs[0]["departureDate"],
                    "arrive": legs[-1]["arrivalDate"],
                    "depart_utc": legs[0].get("departureDateUtc"),
                    # Last leg's local departure: decides whether that leg falls outside the
                    # day-before window (and so carries a GoWild Early Booking charge).
                    "last_depart": legs[-1]["departureDate"],
                    "layover_min": sum(_minutes(s.get("duration")) for s in f.get("stops") or []),
                    "via": ",".join(l["arrivalStation"] for l in legs[:-1]),
                    "stops": len(legs) - 1,
                    "duration": f.get("duration"),
                    "partner": int(carriers != {"F9"}),
                    "gw_open": int(gw_open),
                    "gw_price": _price(f.get("goWildFare")) if gw_open else None,
                    "seats_text": f.get("goWildFareSeatsRemaining"),
                    "seats": _seats(f.get("goWildFareSeatsRemaining")),
                    "standard": _price(f.get("standardFare")),
                    "den": _price(f.get("discountDenFare")),
                })
        return {"itins": itins, "out_of_range": bool(data.get("isGoWildOutOfRange"))}


def search_url_for(origin, dest, d: date):
    """Frontier's flight-select page for a one-way, one-adult search."""
    q = urllib.parse.urlencode({"o1": origin, "d1": dest, "dd1": d.strftime("%b %d, %Y"),
                                "ADT": 1, "mon": "true", "promo": ""})
    return f"{BASE}/Flight/InternalSelect?{q}"


def _price(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return round(v, 2) if v > 0 else None


def _minutes(hms):
    """'02:54:00' -> 174"""
    try:
        h, m, *_ = str(hms).split(":")
        return int(h) * 60 + int(m)
    except (ValueError, TypeError):
        return 0


def _seats(text):
    """'2 Seats Left!' -> 2. None when Frontier shows no count (plenty left, or closed)."""
    m = _SEATS_RE.search(str(text)) if text else None
    return int(m.group(1)) if m else None
