"""SQLite store: latest state of every itinerary plus a snapshot each time it changes."""
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS stations (
    code TEXT PRIMARY KEY, city TEXT, state TEXT, country TEXT, country_name TEXT,
    domestic INTEGER, served INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS schedules (
    origin TEXT, dest TEXT, fetched TEXT, disabled TEXT, last_date TEXT,
    PRIMARY KEY (origin, dest));
CREATE TABLE IF NOT EXISTS searches (
    origin TEXT, dest TEXT, date TEXT, fetched_at TEXT, status TEXT, error TEXT,
    n_itins INTEGER, n_open INTEGER, low_seats INTEGER DEFAULT 0,
    PRIMARY KEY (origin, dest, date));
CREATE TABLE IF NOT EXISTS itins (
    id INTEGER PRIMARY KEY, origin TEXT, dest TEXT, date TEXT, flights TEXT,
    depart TEXT, arrive TEXT, depart_utc TEXT, last_depart TEXT, layover_min INTEGER,
    via TEXT, stops INTEGER, duration TEXT,
    partner INTEGER, gw_open INTEGER, gw_price REAL, seats_text TEXT, seats INTEGER,
    standard REAL, den REAL, first_seen TEXT, first_open TEXT, last_checked TEXT,
    gone INTEGER DEFAULT 0,
    UNIQUE (origin, dest, date, flights));
CREATE INDEX IF NOT EXISTS itins_by_date ON itins (origin, date, gw_open);
CREATE TABLE IF NOT EXISTS snaps (
    itin_id INTEGER, ts TEXT, gw_open INTEGER, gw_price REAL, seats_text TEXT,
    seats INTEGER, standard REAL);
CREATE INDEX IF NOT EXISTS snaps_by_itin ON snaps (itin_id, ts);
"""

_TRACKED = ("gw_open", "gw_price", "seats_text", "standard")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path=config.DB_PATH):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(itins)")}
        for col, typ in (("last_depart", "TEXT"), ("layover_min", "INTEGER")):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE itins ADD COLUMN {col} {typ}")
        self.lock = threading.Lock()

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    # ------------------------------------------------------------ meta

    def get_meta(self, k):
        r = self.one("SELECT v FROM meta WHERE k=?", (k,))
        return r["v"] if r else None

    def set_meta(self, k, v):
        with self.lock:
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))

    # ------------------------------------------------------------ markets

    def save_markets(self, stations, served):
        with self.lock, self.conn:
            self.conn.execute("BEGIN")
            self.conn.execute("UPDATE stations SET served=0")
            for s in stations.values():
                self.conn.execute(
                    "INSERT INTO stations (code, city, state, country, country_name, domestic, served)"
                    " VALUES (?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET city=excluded.city,"
                    " state=excluded.state, country=excluded.country, country_name=excluded.country_name,"
                    " domestic=excluded.domestic, served=excluded.served",
                    (s["code"], s["city"], s["state"], s["country"], s["country_name"],
                     int(s["domestic"]), int(s["code"] in served)))
            self.conn.execute("COMMIT")
        self.set_meta("markets_fetched", now_iso())

    def set_routes(self, routes):
        self.set_meta("routes", json.dumps(routes))

    def routes(self):
        """{origin: [dest, ...]} from the last markets fetch, or None before the first one."""
        raw = self.get_meta("routes")
        return json.loads(raw) if raw else None

    def set_served(self, served):
        with self.lock, self.conn:
            self.conn.execute("BEGIN")
            self.conn.execute("UPDATE stations SET served=0")
            self.conn.executemany("UPDATE stations SET served=1 WHERE code=?", [(c,) for c in served])
            self.conn.execute("COMMIT")

    def station(self, code):
        return self.one("SELECT * FROM stations WHERE code=?", (code,))

    def served(self):
        return self.q("SELECT * FROM stations WHERE served=1 ORDER BY code")

    # ------------------------------------------------------------ schedules

    def get_schedule(self, origin, dest):
        r = self.one("SELECT * FROM schedules WHERE origin=? AND dest=?", (origin, dest))
        if r:
            r["disabled"] = set(json.loads(r["disabled"]))
        return r

    def save_schedule(self, origin, dest, fetched, disabled, last_date):
        with self.lock:
            self.conn.execute("INSERT OR REPLACE INTO schedules VALUES (?,?,?,?,?)",
                              (origin, dest, fetched, json.dumps(disabled), last_date))

    # ------------------------------------------------------------ searches

    def searches(self, origin):
        return {(r["dest"], r["date"]): r for r in
                self.q("SELECT * FROM searches WHERE origin=?", (origin,))}

    def save_error(self, origin, dest, d, error):
        with self.lock:
            self.conn.execute(
                "INSERT INTO searches (origin, dest, date, fetched_at, status, error, n_itins, n_open)"
                " VALUES (?,?,?,?,?,?,0,0) ON CONFLICT(origin, dest, date) DO UPDATE SET"
                " fetched_at=excluded.fetched_at, status='error', error=excluded.error",
                (origin, dest, d, now_iso(), "error", error))

    def save_search(self, origin, dest, d, result):
        """Upsert itineraries, snapshot the ones that changed, mark vanished ones gone."""
        ts = now_iso()
        itins = result["itins"]
        n_open = sum(i["gw_open"] for i in itins)
        low = int(any(i["gw_open"] and i["seats"] is not None for i in itins))
        with self.lock, self.conn:
            c = self.conn
            c.execute("BEGIN")
            seen = []
            for it in itins:
                row = c.execute("SELECT * FROM itins WHERE origin=? AND dest=? AND date=? AND flights=?",
                                (origin, dest, d, it["flights"])).fetchone()
                if row is None:
                    cur = c.execute(
                        "INSERT INTO itins (origin, dest, date, flights, depart, arrive, depart_utc, last_depart,"
                        " layover_min, via, stops, duration, partner, gw_open, gw_price, seats_text, seats,"
                        " standard, den, first_seen, first_open, last_checked)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (origin, dest, d, it["flights"], it["depart"], it["arrive"], it["depart_utc"],
                         it["last_depart"], it["layover_min"], it["via"], it["stops"], it["duration"], it["partner"], it["gw_open"],
                         it["gw_price"], it["seats_text"], it["seats"], it["standard"], it["den"],
                         ts, ts if it["gw_open"] else None, ts))
                    iid, changed = cur.lastrowid, True
                else:
                    iid = row["id"]
                    changed = row["gone"] or any(row[k] != it[k] for k in _TRACKED)
                    c.execute(
                        "UPDATE itins SET depart=?, arrive=?, depart_utc=?, last_depart=?, layover_min=?,"
                        " gw_open=?, gw_price=?, seats_text=?, seats=?, standard=?, den=?, last_checked=?,"
                        " gone=0, first_open=COALESCE(first_open, ?) WHERE id=?",
                        (it["depart"], it["arrive"], it["depart_utc"], it["last_depart"], it["layover_min"],
                         it["gw_open"], it["gw_price"],
                         it["seats_text"], it["seats"], it["standard"], it["den"], ts,
                         ts if it["gw_open"] else None, iid))
                if changed:
                    c.execute("INSERT INTO snaps VALUES (?,?,?,?,?,?,?)",
                              (iid, ts, it["gw_open"], it["gw_price"], it["seats_text"], it["seats"],
                               it["standard"]))
                seen.append(iid)
            # Itineraries Frontier no longer lists (sold out entirely / departed) -> gone.
            # (With nothing listed, every remaining row is gone; "NOT IN (NULL)" would match none.)
            keep = f" AND id NOT IN ({','.join('?' * len(seen))})" if seen else ""
            for r in c.execute(f"SELECT id FROM itins WHERE origin=? AND dest=? AND date=? AND gone=0{keep}",
                               (origin, dest, d, *seen)).fetchall():
                c.execute("UPDATE itins SET gone=1, gw_open=0, last_checked=? WHERE id=?", (ts, r["id"]))
                c.execute("INSERT INTO snaps VALUES (?,?,0,NULL,'gone',NULL,NULL)", (r["id"], ts))
            c.execute(
                "INSERT OR REPLACE INTO searches VALUES (?,?,?,?,?,?,?,?,?)",
                (origin, dest, d, ts, "ok", None, len(itins), n_open, low))
            c.execute("COMMIT")
        return n_open

    def prune(self, before_date):
        """Forget searches and itineraries for dates that have passed."""
        with self.lock, self.conn:
            self.conn.execute("BEGIN")
            self.conn.execute("DELETE FROM snaps WHERE itin_id IN (SELECT id FROM itins WHERE date < ?)",
                              (before_date,))
            self.conn.execute("DELETE FROM itins WHERE date < ?", (before_date,))
            self.conn.execute("DELETE FROM searches WHERE date < ?", (before_date,))
            self.conn.execute("COMMIT")
