"""Saved GoWild alerts, checked after every search of their route/date, delivered to Signal.

An alert watches one origin -> destination on one date, optionally narrowed to a departure
time window, nonstops, and a maximum price. After each search it compares the matching
GoWild-open itineraries with what it saw last time and notifies when:
  - a matching itinerary opens (new seats),
  - a matching itinerary's GoWild price drops,
  - a matching itinerary's seats fall to `low_seats` or fewer (and again on each further drop),
  - a matching itinerary that showed a low seat count goes back to plain "Available",
  - (once) everything that matched has closed.
Seat counts only exist when Frontier shows "N Seats Left"; otherwise seats are None = Available.
The first check after creating an alert sends a "now watching" summary of what's open.
"""
import json
import logging
import os
import urllib.request
from datetime import date

from .db import now_iso
from .frontier import search_url_for

log = logging.getLogger("alerts")

NOTIFY_URL = os.environ.get("NOTIFY_URL", "http://host.docker.internal:8095").rstrip("/")
NOTIFY_CHANNEL = os.environ.get("NOTIFY_CHANNEL", "frontier")

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY, origin TEXT, dest TEXT, date TEXT,
    depart_after TEXT, depart_before TEXT, nonstop INTEGER DEFAULT 0, max_price REAL,
    on_open INTEGER DEFAULT 1, on_drop INTEGER DEFAULT 1, active INTEGER DEFAULT 1,
    created TEXT, last_checked TEXT, last_fired TEXT, last_message TEXT, state TEXT,
    low_seats INTEGER, on_restock INTEGER DEFAULT 0);
"""
_FIELDS = ("origin", "dest", "date", "depart_after", "depart_before", "nonstop", "max_price",
           "on_open", "on_drop", "low_seats", "on_restock")
_UNKNOWN = "?"  # seat count not recorded (state saved before seat tracking)


def _values(a):
    return (a["origin"], a["dest"], a["date"], a.get("depart_after") or None, a.get("depart_before") or None,
            int(bool(a.get("nonstop"))), a.get("max_price"), int(a.get("on_open", True)),
            int(a.get("on_drop", True)), a.get("low_seats"), int(bool(a.get("on_restock"))))


def _load_state(raw):
    """-> {flights_key: {"p": price, "s": seats|None|"?"}} or None (never checked)."""
    st = json.loads(raw or "null")
    if st is None:
        return None
    return {k: (v if isinstance(v, dict) else {"p": v, "s": _UNKNOWN}) for k, v in st["flights"].items()}


class Alerts:
    def __init__(self, db):
        self.db = db
        with db.lock:
            db.conn.executescript(SCHEMA)
            cols = {r[1] for r in db.conn.execute("PRAGMA table_info(alerts)")}
            for col, typ in (("low_seats", "INTEGER"), ("on_restock", "INTEGER DEFAULT 0")):
                if col not in cols:
                    db.conn.execute(f"ALTER TABLE alerts ADD COLUMN {col} {typ}")

    # ------------------------------------------------------------ CRUD

    def list(self):
        rows = self.db.q("SELECT * FROM alerts ORDER BY date, id")
        for r in rows:
            st = _load_state(r.pop("state"))
            r["matching"] = len(st) if st is not None else None
            r["best"] = min(v["p"] for v in st.values()) if st else None
            known = [v["s"] for v in (st or {}).values() if isinstance(v["s"], int)]
            r["fewest_seats"] = min(known) if known else None
        return rows

    def create(self, a):
        with self.db.lock:
            cur = self.db.conn.execute(
                f"INSERT INTO alerts ({', '.join(_FIELDS)}, active, created)"
                f" VALUES ({','.join('?' * len(_FIELDS))}, 1, ?)", (*_values(a), now_iso()))
            return cur.lastrowid

    def get(self, aid):
        return self.db.one("SELECT * FROM alerts WHERE id=?", (aid,))

    def update(self, aid, a):
        """Replace an alert's route and filters. Its baseline is reset, so the next check sends a
        fresh "Now watching" summary under the new settings."""
        with self.db.lock:
            self.db.conn.execute(
                f"UPDATE alerts SET {', '.join(f + '=?' for f in _FIELDS)}, active=1, state=NULL,"
                " last_checked=NULL WHERE id=?", (*_values(a), aid))

    def set_active(self, aid, active):
        with self.db.lock:
            self.db.conn.execute("UPDATE alerts SET active=? WHERE id=?", (int(active), aid))

    def delete(self, aid):
        with self.db.lock:
            self.db.conn.execute("DELETE FROM alerts WHERE id=?", (aid,))

    def watched(self, today: date):
        """(origin, dest, date) of active alerts that haven't passed, for the poller."""
        return self.db.q("SELECT DISTINCT origin, dest, date FROM alerts WHERE active=1 AND date>=?",
                         (today.isoformat(),))

    # ------------------------------------------------------------ checking

    def _matches(self, a):
        rows = self.db.q(
            "SELECT flights, depart, arrive, via, stops, gw_price, seats, seats_text FROM itins"
            " WHERE origin=? AND dest=? AND date=? AND gw_open=1 AND gone=0",
            (a["origin"], a["dest"], a["date"]))
        out = []
        for r in rows:
            t = r["depart"][11:16]
            if a["depart_after"] and t < a["depart_after"]:
                continue
            if a["depart_before"] and t > a["depart_before"]:
                continue
            if a["nonstop"] and r["stops"]:
                continue
            if a["max_price"] is not None and (r["gw_price"] or 0) > a["max_price"]:
                continue
            out.append(r)
        return sorted(out, key=lambda r: (r["gw_price"], r["depart"]))

    def check(self, origin, dest, d: str):
        """Run after a search of origin->dest on d has been saved."""
        for a in self.db.q("SELECT * FROM alerts WHERE active=1 AND origin=? AND dest=? AND date=?",
                           (origin, dest, d)):
            try:
                self._check_one(a)
            except Exception:
                log.exception("alert %s check failed", a["id"])

    def _check_one(self, a):
        matches = self._matches(a)
        now = {m["flights"]: {"p": m["gw_price"], "s": m["seats"]} for m in matches}
        seen = _load_state(a["state"])
        events = []   # (title, body, priority), most important first
        if seen is None:
            events.append(("Now watching", _summary(matches) if matches else "Nothing matching is open yet. "
                           "You'll get a message when a GoWild seat opens.", "default"))
        else:
            old = {m["flights"]: seen[m["flights"]] for m in matches if m["flights"] in seen}
            opened = [m for m in matches if m["flights"] not in seen]
            if a["on_open"] and opened:
                events.append((f"GoWild seat{'s' if len(opened) > 1 else ''} opened", _summary(opened), "high"))
            n = a["low_seats"]
            if n is not None:
                low = [m for m in matches if m["flights"] in old and m["seats"] is not None and m["seats"] <= n
                       and old[m["flights"]]["s"] != _UNKNOWN
                       and (old[m["flights"]]["s"] is None or m["seats"] < old[m["flights"]]["s"])]
                if low:
                    events.append((f"Down to {min(m['seats'] for m in low)} seat{'s' if min(m['seats'] for m in low) > 1 else ''} left",
                                   "\n".join(f"{_line(m)}  (was {_seats_word(old[m['flights']]['s'])})" for m in low), "high"))
            if a["on_drop"]:
                dropped = [m for m in matches if m["flights"] in old and m["gw_price"] < old[m["flights"]]["p"] - 0.009]
                if dropped:
                    events.append(("GoWild price dropped", "\n".join(
                        f"{_line(m)}  (was ${old[m['flights']]['p']:.2f})" for m in dropped), "high"))
            if a["on_restock"]:
                back = [m for m in matches if m["flights"] in old and m["seats"] is None
                        and isinstance(old[m["flights"]]["s"], int)]
                if back:
                    events.append(("Seats back to Available", "\n".join(
                        f"{_line(m)}  (was {_seats_word(old[m['flights']]['s'])})" for m in back), "default"))
            if a["on_open"] and seen and not now:
                events.append(("Matching GoWild seats closed", "Nothing matching is open right now. "
                               "Still watching; you'll hear if it reopens.", "low"))
        ts = now_iso()
        with self.db.lock:
            self.db.conn.execute("UPDATE alerts SET state=?, last_checked=? WHERE id=?",
                                 (json.dumps({"flights": now}), ts, a["id"]))
        if not events:
            return
        title, _, prio = events[0]
        if len(events) == 1:
            body = events[0][1]
        else:  # several things changed in one check: one message, a section each
            body = "\n\n".join(f"{t}:\n{b}" for t, b, _ in events)
            prio = "high" if any(p == "high" for _, _, p in events) else prio
        if self._send(f"{title}: {a['origin']} → {a['dest']} {_nice_date(a['date'])}",
                      f"{_header(a)}\n{body}", prio, a):
            with self.db.lock:
                self.db.conn.execute("UPDATE alerts SET last_fired=?, last_message=? WHERE id=?",
                                     (ts, " + ".join(t for t, _, _ in events), a["id"]))

    def _send(self, title, message, priority, a):
        payload = {"to": NOTIFY_CHANNEL, "source": "gowild", "title": title, "message": message,
                   "priority": priority, "tags": ["gowild", a["dest"].lower()],
                   "link": search_url_for(a["origin"], a["dest"], date.fromisoformat(a["date"]))}
        req = urllib.request.Request(f"{NOTIFY_URL}/notify", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                ok = 200 <= r.status < 300
        except Exception as e:
            log.warning("notify failed for alert %s: %s", a["id"], e)
            return False
        log.info("alert %s sent: %s", a["id"], title)
        return ok


def _nice_date(iso):
    return date.fromisoformat(iso).strftime("%a %b %-d")


def _seats_word(s):
    return "Available" if s is None else f"{s} left"


def _header(a):
    bits = []
    if a["depart_after"] or a["depart_before"]:
        bits.append(f"departing {a['depart_after'] or '00:00'}–{a['depart_before'] or '23:59'}")
    if a["nonstop"]:
        bits.append("nonstop only")
    if a["max_price"] is not None:
        bits.append(f"≤ ${a['max_price']:.0f}")
    return "Filter: " + ", ".join(bits) if bits else "Any GoWild flight"


def _line(m):
    route = "nonstop" if not m["stops"] else "via " + m["via"].replace(",", ", ")
    seats = f" · {m['seats_text']}" if m["seats_text"] else ""
    return f"F9 {m['flights'].replace('+', '+')} {m['depart'][11:16]}→{m['arrive'][11:16]} {route} ${m['gw_price']:.2f}{seats}"


def _summary(matches, limit=6):
    lines = [_line(m) for m in matches[:limit]]
    if len(matches) > limit:
        lines.append(f"…and {len(matches) - limit} more")
    return "\n".join(lines)
