"""
David Lloyd padel court sniper.

Design goals (in order of importance for winning a race against other bots):
  1. Know the *server's* clock, not ours  -> measure offset from HTTP Date headers.
  2. Have everything ready before 08:00   -> logged in, token fresh, TLS/HTTP2
                                             connections already open and warm.
  3. Arrive at the server exactly on time -> fire at T - one-way latency, then
                                             a short staggered burst to cover jitter.
  4. Do the minimum work in the hot path  -> requests pre-built; no parsing until
                                             a response comes back.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import logging
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from string import Template
from zoneinfo import ZoneInfo

import httpx
import yaml

log = logging.getLogger("dlbot")
LONDON = ZoneInfo("Europe/London")


# --------------------------------------------------------------------------- #
# Config / templating
# --------------------------------------------------------------------------- #
def render(obj, vars_: dict):
    """Recursively substitute ${var} placeholders in strings/dicts/lists."""
    if isinstance(obj, str):
        return Template(obj).safe_substitute(vars_)
    if isinstance(obj, dict):
        return {k: render(v, vars_) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render(v, vars_) for v in obj]
    return obj


@dataclass
class Prepared:
    method: str
    url: str
    headers: dict
    body: bytes | None
    label: str


def prepare(step: dict, vars_: dict, label: str) -> Prepared:
    s = render(step, vars_)
    body = None
    if "json" in s:
        body = json.dumps(s["json"], separators=(",", ":")).encode()
        s.setdefault("headers", {}).setdefault("content-type", "application/json")
    elif "data" in s:
        body = s["data"].encode() if isinstance(s["data"], str) else s["data"]
    return Prepared(s.get("method", "GET").upper(), s["url"], s.get("headers", {}), body, label)


def load_hooks(path: str | None):
    if not path:
        return None
    spec = importlib.util.spec_from_file_location("dl_hooks", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def dig(obj, dotted: str):
    for part in dotted.split("."):
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    return obj


# --------------------------------------------------------------------------- #
# Clock: estimate (server_time - local_time) to ~RTT/2 precision
# --------------------------------------------------------------------------- #
async def measure_clock(client: httpx.AsyncClient, url: str, budget_s: float = 3.0):
    """
    The Date header only has 1-second resolution, so a single sample is useless.
    Trick: poll quickly and catch the moment the Date header's second ticks over.
    At that tick, the server's clock was at exactly N.000s somewhere between our
    send and receive - so we know the offset to within the RTT of that request.
    """
    rtts, prev, best = [], None, None
    end = time.time() + budget_s
    while time.time() < end:
        t0 = time.time()
        r = await client.head(url)
        t1 = time.time()
        rtts.append(t1 - t0)
        d = r.headers.get("date")
        if not d:
            break
        server_sec = parsedate_to_datetime(d).timestamp()
        if prev is not None and server_sec > prev[0]:
            # Tick happened between prev request's server-processing and this one's.
            # Upper bound of tick: this request's local midpoint; lower: prev midpoint.
            lo, hi = prev[1], (t0 + t1) / 2
            cand = (server_sec - (lo + hi) / 2, hi - lo)  # (offset, uncertainty)
            if best is None or cand[1] < best[1]:
                best = cand
        prev = (server_sec, (t0 + t1) / 2)
    rtt = statistics.median(rtts) if rtts else 0.05
    if best is None:
        log.warning("No Date-header tick observed; assuming local clock is correct")
        return 0.0, rtt
    log.info("clock offset %+0.1f ms (+/- %0.1f ms), median RTT %0.1f ms",
             best[0] * 1e3, best[1] * 500, rtt * 1e3)
    return best[0], rtt


async def sleep_until(local_ts: float):
    """
    Coarse asyncio sleep, then a *cooperative* spin (sleep(0) yields to the
    loop) for the last few ms. A blocking spin would stall other in-flight
    attempts that are trying to write their requests.
    """
    remaining = local_ts - time.time()
    if remaining > 0.02:
        await asyncio.sleep(remaining - 0.015)
    while time.time() < local_ts:
        await asyncio.sleep(0)


def build_preferences(cfg: dict, day: "date") -> list[dict]:
    """
    Preferences for a booking date. With `schedule`, pick weekday/weekend times
    and interleave them across courts so the first few attempts each target a
    *different* start time on a *different* court (all times are equally wanted,
    so spreading the first wave beats rival bots that all aim at one slot).
    Falls back to an explicit `preferences` list.
    """
    sched = cfg.get("schedule")
    if not sched:
        return cfg["preferences"]
    rule = sched["weekend" if day.weekday() >= 5 else "weekday"]
    if not rule:
        return []
    times, courts = rule["times"], rule["courts"]
    return [{"court_id": courts[(t + r) % len(courts)], "time": times[t]}
            for r in range(len(courts)) for t in range(len(times))]


# --------------------------------------------------------------------------- #
# Bot
# --------------------------------------------------------------------------- #
class Bot:
    def __init__(self, cfg: dict, release_at: datetime, dry_run: bool):
        self.cfg = cfg
        self.release_at = release_at
        self.dry_run = dry_run
        self.timing = cfg.get("timing", {})
        self.hooks = load_hooks(cfg.get("hooks_file"))
        target_date = release_at.date() + timedelta(days=cfg.get("days_ahead", 14))
        self.vars = {
            **cfg.get("vars", {}),
            "date": target_date.isoformat(),
            "date_dmy": target_date.strftime("%d/%m/%Y"),
        }
        self.prefs = build_preferences(cfg, target_date)
        n = self.timing.get("connections", 4)
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
        # Several independent clients = several independent TCP+TLS connections,
        # so one slow/retransmitting connection can't block the others.
        self.clients = [
            httpx.AsyncClient(http2=True, limits=limits, timeout=httpx.Timeout(10.0),
                              headers=cfg.get("default_headers", {}))
            for _ in range(n)
        ]
        self.won = asyncio.Event()

    async def close(self):
        await asyncio.gather(*(c.aclose() for c in self.clients))

    async def send(self, client: httpx.AsyncClient, p: Prepared) -> httpx.Response:
        return await client.request(p.method, p.url, headers=p.headers, content=p.body)

    # -- phase 1: auth --------------------------------------------------------
    async def login(self):
        step = self.cfg.get("login")
        if not step:
            return
        p = prepare(step, self.vars, "login")
        r = await self.send(self.clients[0], p)
        r.raise_for_status()
        data = r.json()
        for var, path in step.get("extract", {}).items():
            self.vars[var] = dig(data, path)
        log.info("logged in; extracted %s", list(step.get("extract", {})))

    # -- phase 2: warm connections -------------------------------------------
    async def warm(self):
        url = render(self.cfg["warmup_url"], self.vars)
        hdrs = render(self.cfg.get("warmup_headers", {}), self.vars)
        await asyncio.gather(*(c.get(url, headers=hdrs) for c in self.clients),
                             return_exceptions=True)

    # -- phase 3: the race ----------------------------------------------------
    def booking_requests(self, availability: dict | None) -> list[Prepared]:
        prefs = self.prefs
        out = []
        for i, pref in enumerate(prefs):
            v = {**self.vars, **pref}
            if availability is not None and self.hooks:
                extra = self.hooks.extract_slot(availability, v)
                if extra is None:
                    continue  # this preference isn't available
                v.update(extra)
            out.append(prepare(self.cfg["book"], v, f"pref{i}:{pref}"))
        return out

    def is_success(self, r: httpx.Response) -> bool:
        ok = self.cfg.get("success", {})
        if r.status_code not in ok.get("status", [200, 201]):
            return False
        needle = ok.get("body_contains")
        return needle is None or needle in r.text

    async def attempt(self, client, p: Prepared, fire_at: float, idx: int):
        await sleep_until(fire_at)
        if self.won.is_set():
            return None
        sent = time.time()
        try:
            r = await self.send(client, p)
        except Exception as e:  # noqa: BLE001
            log.warning("[%d] %s error: %s", idx, p.label, e)
            return None
        log.info("[%d] %s -> %d in %.0fms (sent at T%+.0fms) %s", idx, p.label,
                 r.status_code, (time.time() - sent) * 1e3,
                 (sent - self.t_local) * 1e3, r.text[:160].replace("\n", " "))
        if self.is_success(r):
            self.won.set()
            return p, r
        return None

    async def fire_burst(self, reqs: list[Prepared], start_local: float):
        """
        For each preference (best first) fire `burst` staggered attempts spread
        across all warm connections. Preferences are tried in parallel with a
        small delay between them so the top choice always hits first.
        """
        burst = self.timing.get("burst", 6)
        spacing = self.timing.get("spacing_ms", 15) / 1e3
        pref_gap = self.timing.get("pref_gap_ms", 5) / 1e3
        tasks, k = [], 0
        for pi, p in enumerate(reqs[: self.timing.get("max_prefs_in_burst", 3)]):
            for b in range(burst):
                client = self.clients[k % len(self.clients)]
                tasks.append(asyncio.create_task(
                    self.attempt(client, p, start_local + pi * pref_gap + b * spacing, k)))
                k += 1
        for coro in asyncio.as_completed(tasks):
            res = await coro
            if res:
                for t in tasks:
                    t.cancel()
                return res
        return None

    async def run(self):
        T_server = self.release_at.timestamp()
        tz = self.release_at.tzinfo

        # Login well ahead (token must not expire before 08:00).
        login_lead = self.timing.get("login_lead_s", 90)
        await sleep_until(T_server - login_lead)
        await self.login()

        # Clock sync against the actual booking host.
        offset, rtt = await measure_clock(self.clients[0], render(self.cfg["warmup_url"], self.vars))
        one_way = rtt / 2
        # Local time at which the server's clock reads T, minus flight time, plus safety.
        self.t_local = T_server - offset
        fire_local = self.t_local - one_way + self.timing.get("fire_offset_ms", 0) / 1e3
        log.info("release %s | fire at local %s (one-way %.0fms)",
                 self.release_at.strftime("%H:%M:%S"),
                 datetime.fromtimestamp(fire_local, tz).strftime("%H:%M:%S.%f")[:-3],
                 one_way * 1e3)

        # Keep connections hot: re-warm a few seconds before (servers/LBs
        # drop idle connections after ~60s).
        await sleep_until(self.t_local - self.timing.get("warm_lead_s", 4))
        await self.warm()

        if self.dry_run:
            reqs = self.booking_requests(None)
            for p in reqs:
                log.info("DRY RUN would send: %s %s %s", p.method, p.url, (p.body or b"")[:300])
            return None

        mode = self.cfg.get("mode", "direct")
        if mode == "direct":
            # Slot identifiers are predictable: book blind at T.
            result = await self.fire_burst(self.booking_requests(None), fire_local)
        else:
            # Need slot ids from the availability call first.
            result = await self.lookup_then_book(fire_local)

        if result:
            p, r = result
            log.info("BOOKED %s", p.label)
        else:
            log.error("No booking succeeded")
        return result

    async def lookup_then_book(self, fire_local: float):
        avail = prepare(self.cfg["availability"], self.vars, "availability")
        poll_ms = self.timing.get("poll_ms", 40) / 1e3
        deadline = fire_local + self.timing.get("give_up_after_s", 20)
        i = 0
        while time.time() < deadline:
            # Stagger polls across connections; first one lands right at T.
            await sleep_until(fire_local + i * poll_ms)
            client = self.clients[i % len(self.clients)]
            i += 1
            try:
                r = await self.send(client, avail)
                data = r.json()
            except Exception as e:  # noqa: BLE001
                log.warning("availability poll %d failed: %s", i, e)
                continue
            reqs = self.booking_requests(data)
            if reqs:
                log.info("availability poll %d found %d candidate(s)", i, len(reqs))
                res = await self.fire_burst(reqs, time.time())
                if res:
                    return res
        return None


# --------------------------------------------------------------------------- #
def next_release(cfg: dict, at: str | None) -> datetime:
    if at:
        if at.startswith("now+"):
            return datetime.now(LONDON) + timedelta(seconds=float(at[4:]))
        return datetime.fromisoformat(at).replace(tzinfo=LONDON)
    hh, mm = map(int, cfg.get("release_time", "08:00").split(":"))
    now = datetime.now(LONDON)
    t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--at", help="override release time: ISO local time or now+SECONDS")
    ap.add_argument("--dry-run", action="store_true", help="do everything except send bookings")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s.%(msecs)03d %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # no per-request log I/O in the hot path
    cfg = yaml.safe_load(Path(args.config).read_text())
    release = next_release(cfg, args.at)
    booking_date = release.date() + timedelta(days=cfg.get("days_ahead", 14))
    log.info("target release %s, booking date %s", release.isoformat(), booking_date.isoformat())

    # The scheduled task runs every day; a day type with no slots just exits.
    prefs = build_preferences(cfg, booking_date)
    if not prefs:
        log.info("no slots wanted on a %s - nothing to do", booking_date.strftime("%A"))
        sys.exit(0)
    log.info("%s: %d slots, first wave: %s", booking_date.strftime("%A"), len(prefs),
             ", ".join(f"{p['time']} {p['court_id']}" for p in prefs[:cfg.get("timing", {}).get("max_prefs_in_burst", 3)]))

    async def go():
        bot = Bot(cfg, release, args.dry_run)
        try:
            return await bot.run()
        finally:
            await bot.close()

    ok = asyncio.run(go())
    sys.exit(0 if ok or args.dry_run else 1)


if __name__ == "__main__":
    main()
