"""24/7 scheduler: keeps every (destination, date) in the GoWild window re-searched on its tier's interval."""
import logging
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config
from .db import DB, now_iso
from .frontier import Client, FrontierError

log = logging.getLogger("poller")
KEEP_DAYS = 14  # history kept for past dates


def _age_min(iso):
    if not iso:
        return float("inf")
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 60


class Poller:
    def __init__(self, db: DB, client: Client, alerts=None):
        self.db, self.client, self.alerts = db, client, alerts
        # The UI's choice survives restarts; the ORIGIN env var is only the first-run default.
        self.origin = db.get_meta("origin") or config.ORIGIN
        self.tz = ZoneInfo(config.TZ)
        self.urgent = deque()          # (origin, dest, date) pushed by the UI's refresh button
        self.wake = threading.Event()
        self.block_streak = 0
        self.status = {"state": "starting", "current": None, "blocked_until": None,
                       "last_ok": None, "last_error": None, "searches_ok": 0, "errors": 0}

    # ------------------------------------------------------------ public

    def today(self):
        return datetime.now(self.tz).date()

    def request_refresh(self, dest, d, origin=None, front=False):
        item = (origin or self.origin, dest, d)
        self.urgent.appendleft(item) if front else self.urgent.append(item)
        self.wake.set()

    def set_origin(self, code):
        """Switch the airport being polled. Searches already saved for other origins are kept."""
        routes = self.db.routes() or {}
        if code not in routes:
            raise ValueError(f"Frontier doesn't sell flights from {code}")
        self.origin = code
        self.db.set_meta("origin", code)
        self.db.set_served(routes[code])
        self.urgent.clear()
        log.info("origin switched to %s", code)
        self.wake.set()

    def start(self):
        threading.Thread(target=self._run, name="poller", daemon=True).start()

    def snapshot(self):
        tasks = self._tasks()
        due = sum(1 for t in tasks if t["due_in"] <= 0)
        return {**self.status, "origin": self.origin, "today": self.today().isoformat(),
                "tasks": len(tasks), "due_now": due, "urgent": len(self.urgent),
                "requests_made": self.client.requests_made,
                "markets_fetched": self.db.get_meta("markets_fetched")}

    # ------------------------------------------------------------ planning

    def _dates_for(self, station, sched):
        today = self.today()
        if station["domestic"]:
            ahead = max(config.DOMESTIC_DAYS_AHEAD, config.DOMESTIC_EARLY_DAYS)
        else:
            ahead = config.INTERNATIONAL_DAYS_AHEAD
        out = []
        for i in range(ahead + 1):
            d = today + timedelta(days=i)
            if sched:
                if sched["last_date"] is None or d.isoformat() > sched["last_date"]:
                    continue
                if d.isoformat() in sched["disabled"]:
                    continue
            out.append(d)
        return out

    def _interval(self, station, d, prev):
        ahead = (d - self.today()).days
        early = station["domestic"] and ahead > config.DOMESTIC_DAYS_AHEAD
        if early:  # outside the day-before window: Early Booking fares, change slowly
            return config.DOMESTIC_EARLY_EVERY
        if prev and prev.get("low_seats"):
            return config.LOW_SEATS_EVERY
        if station["domestic"]:
            return config.DOMESTIC_TODAY_EVERY if ahead == 0 else config.DOMESTIC_TOMORROW_EVERY
        return config.INTL_NEAR_EVERY if ahead <= 2 else config.INTL_FAR_EVERY

    def _tasks(self):
        """Every (dest, date) to keep fresh, with minutes until it's due (<= 0 = due now)."""
        origin = self.origin
        searches = self.db.searches(origin)
        tasks = []
        for st in self.db.served():
            sched = self.db.get_schedule(origin, st["code"])
            for d in self._dates_for(st, sched):
                prev = searches.get((st["code"], d.isoformat()))
                every = self._interval(st, d, prev)
                if prev and prev["status"] == "error":
                    every = min(every, 30)
                due_in = every - _age_min(prev["fetched_at"] if prev else None)
                # Tie-break: domestic day-before window, then international, then domestic
                # early-booking dates; nearer dates first within each.
                ahead = (d - self.today()).days
                group = (2 if ahead > config.DOMESTIC_DAYS_AHEAD else 0) if st["domestic"] else 1
                rank = (group, abs(ahead - 1))
                tasks.append({"origin": origin, "dest": st["code"], "date": d, "due_in": due_in, "rank": rank,
                              "station": st, "sched": sched})
        self._add_alert_tasks(tasks)
        tasks.sort(key=lambda t: (max(t["due_in"], 0), t["rank"]))
        return tasks

    def _add_alert_tasks(self, tasks):
        """Alert routes are re-searched every ALERT_EVERY minutes, whichever airport the UI shows."""
        if not self.alerts:
            return
        by_key = {(t["origin"], t["dest"], t["date"].isoformat()): t for t in tasks}
        searches = {}
        for w in self.alerts.watched(self.today()):
            o, dest, d = w["origin"], w["dest"], w["date"]
            if o not in searches:
                searches[o] = self.db.searches(o)
            prev = searches[o].get((dest, d))
            due_in = config.ALERT_EVERY - _age_min(prev["fetched_at"] if prev else None)
            t = by_key.get((o, dest, d))
            if t:
                t["due_in"] = min(t["due_in"], due_in)
                t["rank"] = (-1, 0)
                continue
            st = self.db.station(dest)
            if not st:
                continue
            tasks.append({"origin": o, "dest": dest, "date": date.fromisoformat(d), "due_in": due_in,
                          "rank": (-1, 0), "station": st, "sched": self.db.get_schedule(o, dest)})

    # ------------------------------------------------------------ loop

    def _run(self):
        while True:
            try:
                self._step()
            except FrontierError as e:
                self._on_error(e)
            except Exception:
                log.exception("poller step crashed")
                self.status["last_error"] = "internal error (see logs)"
                time.sleep(30)

    def _sleep(self, seconds):
        self.wake.wait(timeout=max(1, seconds))
        self.wake.clear()

    def _step(self):
        bu = self.status["blocked_until"]
        if bu and datetime.fromisoformat(bu) > datetime.now(timezone.utc):
            self.status["state"] = "blocked"
            self._sleep(min(60, (datetime.fromisoformat(bu) - datetime.now(timezone.utc)).total_seconds()))
            return
        self.status["blocked_until"] = None

        if (self.db.routes() is None
                or _age_min(self.db.get_meta("markets_fetched")) > config.MARKETS_MAX_AGE_H * 60):
            self._set_current("route list")
            stations, routes = self.client.get_markets()
            self.db.set_routes(routes)
            self.db.save_markets(stations, set(routes.get(self.origin, [])))
            self.db.prune((self.today() - timedelta(days=KEEP_DAYS)).isoformat())
            self._ok()
            return

        if self.urgent:
            origin, dest, d = self.urgent.popleft()
            self._search(origin, dest, d)
            return

        tasks = self._tasks()
        if not tasks:
            self.status["state"] = "idle"
            self._sleep(300)
            return
        t = tasks[0]
        if t["due_in"] > 0:
            self.status.update(state="idle", current=None)
            self._sleep(t["due_in"] * 60)
            return

        # Learn the route's calendar first so we don't search days it doesn't fly.
        sched, origin = t["sched"], t["origin"]
        if not sched or _age_min(sched["fetched"]) > config.SCHEDULE_MAX_AGE_D * 1440:
            self._set_current(f"schedule {origin}-{t['dest']}")
            try:
                disabled, last = self.client.get_schedule(origin, t["dest"])
            except FrontierError as e:
                if e.blocked:
                    raise
                # Unknown calendar: search every date in the window, retry the calendar later.
                log.warning("schedule %s-%s unreadable: %s", origin, t["dest"], e)
                disabled, last = [], "9999-12-31"
            self.db.save_schedule(origin, t["dest"], now_iso(), disabled, last)
            self._ok()
            return

        self._search(origin, t["dest"], t["date"])

    def _search(self, origin, dest, d):
        self._set_current(f"{origin}-{dest} {d.isoformat()}")
        try:
            result = self.client.search(origin, dest, d)
        except FrontierError as e:
            if not e.blocked:
                self.db.save_error(origin, dest, d.isoformat(), str(e))
            raise
        n_open = self.db.save_search(origin, dest, d.isoformat(), result)
        self.status["searches_ok"] += 1
        log.info("%s-%s %s: %d itineraries, %d GoWild-open", origin, dest, d, len(result["itins"]), n_open)
        self._ok()
        if self.alerts:
            self.alerts.check(origin, dest, d.isoformat())

    def _set_current(self, what):
        self.status.update(state="fetching", current=what)

    def _ok(self):
        self.block_streak = 0
        self.status.update(last_ok=now_iso(), current=None)

    def _on_error(self, e: FrontierError):
        self.status["errors"] += 1
        self.status["last_error"] = f"{now_iso()} {self.status['current']}: {e}"
        log.warning("frontier error on %s: %s (blocked=%s)", self.status["current"], e, e.blocked)
        if e.blocked:
            pause = min(config.BLOCK_PAUSE_MIN * 2 ** self.block_streak, config.BLOCK_PAUSE_MAX_MIN)
            self.block_streak += 1
            until = datetime.now(timezone.utc) + timedelta(minutes=pause)
            self.status.update(state="blocked", blocked_until=until.isoformat(timespec="seconds"))
            self.client.reset_session()
            log.warning("blocked by Frontier; pausing %.0f min", pause)
        self.status["current"] = None
