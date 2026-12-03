import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import logging
import time

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .calendar import load_session
from .data.disclosures import observe, official_news
from .data.snapshots import collect
from .data.stream import subscribe
from .data.upstox import INDEX, Upstox
from .domain import IST, Snapshot, utcstamp
from .journal import new_book
from .research.audit import model_evidence, seal
from .research.providers import Research
from .risk import mark, scale
from .store import identity
from .worker import PortfolioWorker

log = logging.getLogger(__name__)


class Runtime:
    def __init__(self, settings, store=None, http=None):
        self.settings = settings
        self.store = store
        self.http = http or httpx.AsyncClient(timeout=15)
        self.owns_http = http is None
        self.provider = Upstox(settings.upstox, self.http)
        self.scheduler = AsyncIOScheduler(timezone=IST)
        self.owner = identity()
        self.tasks = {}
        self.next_try = {}
        self.state = {
            "worker": "starting",
            "feed": "idle",
            "snapshot": "waiting",
            "errors": {},
        }
        self.day = self.session = self.snapshot = None
        self.quotes, self.actions, self.index = {}, {}, {}
        self.keys = set()
        self.lock = asyncio.Lock()
        self.leased_until = 0.0
        self.active = True
        self.last_rest = 0.0
        self.book_states = {}
        self.session_peaks = {}
        self.audited_day = None

    def start(self):
        if self.settings.scheduler:
            self.scheduler.add_job(
                self.cycle,
                "interval",
                seconds=5,
                max_instances=1,
                coalesce=True,
                next_run_time=datetime.now(IST),
            )
            self.scheduler.start()

    async def stop(self):
        self.active = False
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.owns_http:
            await self.http.aclose()
        if self.store:
            self.store.close()

    def connect(self):
        if self.store is None:
            self.store = self.settings.open_store()
        self.worker = PortfolioWorker(self.store, self.settings.capital, forward=True)
        self.research = Research(
            self.http,
            {
                "groq": self.settings.groq,
                "gemini": self.settings.gemini,
                "freemodel": self.settings.freemodel,
            },
            self.store,
        )
        for name in ("paper", "weekly"):
            rev, book = self.store.read(name)
            if not rev:
                self.store.commit(
                    name,
                    0,
                    new_book(
                        self.settings.capital,
                        "monthly" if name == "paper" else "weekly",
                    ),
                    [],
                )
        self.state["storage"] = "connected"
        self.state["errors"].pop("storage", None)

    def background(self, name, work, retry=60):
        if name in self.tasks or time.monotonic() < self.next_try.get(name, 0):
            return

        async def run():
            try:
                await work()
                self.state["errors"].pop(name, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.state["errors"][name] = type(exc).__name__
                log.warning("Job %s failed (%s)", name, type(exc).__name__)
            finally:
                self.tasks.pop(name, None)
                self.next_try[name] = time.monotonic() + retry

        self.tasks[name] = asyncio.create_task(run())

    async def cycle(self):
        try:
            if self.state.get("storage") != "connected":
                await asyncio.to_thread(self.connect)
            if not self.settings.token or not self.settings.upstox:
                self.state["worker"] = (
                    "configure operator token"
                    if not self.settings.token
                    else "awaiting Upstox Analytics Token"
                )
                return
            now = datetime.now(IST)
            if not await asyncio.to_thread(
                self.store.lease, "market-worker", self.owner, now.timestamp(), 35
            ):
                self.leased_until = 0
                self.state["worker"] = "standby"
                return
            self.leased_until = time.monotonic() + 30
            if self.day != now.date():
                self.session = await load_session(now.date(), self.provider, self.store)
                self.day = now.date()
                self.snapshot, self.quotes, self.keys, self.actions = (
                    None,
                    {},
                    set(),
                    {},
                )
                self.next_try.clear()
                self.session_peaks.clear()
                for field in ("last_frame", "last_rest", "holdings_feed", "session"):
                    self.state.pop(field, None)
                self.state.update(snapshot="waiting", feed="idle")
            if self.session is None:
                self.state.update(worker="exchange closed", feed="idle")
                self.state["last_cycle"] = now.isoformat()
                self.state["errors"].pop("cycle", None)
                return
            session = self.session
            self.state["session"] = session.model_dump(mode="json")
            if now < session.opens - timedelta(minutes=30):
                self.state["worker"] = "waiting for pre-open"
                self.state["last_cycle"] = now.isoformat()
                return
            self.state["worker"] = (
                "monitoring" if now < session.closes else "post-session"
            )
            if self.snapshot is None:
                saved = await asyncio.to_thread(
                    self.store.get, "session-snapshot/" + str(self.day)
                )
                if saved:
                    await asyncio.to_thread(self.restore_snapshot, saved)
            held = await asyncio.to_thread(self.held_keys)
            if now < session.closes + timedelta(minutes=60) and (
                not self.snapshot or self.snapshot.issues(session, now, held)
            ):
                self.background("snapshot", lambda: self.prepare(session), 90)
            if session.observing(now):
                self.state["holdings_feed"] = {
                    "total": len(held),
                    "fresh": sum(
                        k in self.quotes and self.quotes[k].fresh(now) for k in held
                    ),
                }
                targets = held | (
                    {r.member.key for r in self.snapshot.rows[:35]}
                    if self.snapshot
                    else set()
                )
                targets.add(INDEX)
                if targets != self.keys:
                    self.keys = targets
                    if "stream" in self.tasks:
                        self.tasks["stream"].cancel()
                self.background(
                    "stream",
                    lambda: subscribe(self.provider, set(self.keys), self.frame),
                    2,
                )
                if time.monotonic() >= self.last_rest + 15:
                    self.background("quotes", self.refresh_quotes, 12)
                self.background(
                    "news", lambda: self.fetch_news(session, targets - {INDEX}), 15 * 60
                )
            elif "stream" in self.tasks:
                self.tasks["stream"].cancel()
                self.state["feed"] = "closed"
            await self.process(now)
            if now >= session.closes + timedelta(hours=2, minutes=30):
                self.background("research", lambda: self.report(session), 15 * 60)
            self.state["last_cycle"] = now.isoformat()
            self.state["errors"].pop("cycle", None)
        except Exception as exc:
            self.state["worker"] = "waiting for recovery"
            self.state["errors"]["cycle"] = type(exc).__name__
            log.warning("Cycle unavailable (%s)", type(exc).__name__)

    def held_keys(self):
        result = set()
        for name in ("paper", "weekly"):
            _, book = self.store.read(name)
            if book:
                result.update(book["positions"])
        return result

    async def prepare(self, session):
        self.state["snapshot"] = "collecting finalized prices and corporate actions"
        try:
            snap, actions = await collect(
                session, self.provider, self.store, self.settings.basis
            )
        except ValueError as exc:
            if session == self.session:
                self.state["snapshot"] = (
                    str(exc)
                    if str(exc) == "Official prior-session closing files unavailable"
                    else "Snapshot inputs failed validation"
                )
            raise
        if session != self.session:
            return
        self.snapshot, self.actions = snap, actions
        held = await asyncio.to_thread(self.held_keys)
        issues = snap.issues(session, datetime.now(IST), held)
        self.state["snapshot"] = ", ".join(issues) if issues else "ready"
        if not issues:
            await asyncio.to_thread(
                self.store.put, "session-snapshot/" + str(session.day), snap.id
            )

    def restore_snapshot(self, key):
        bundle = self.store.get("evidence/" + key)
        if bundle:
            self.snapshot, self.actions = (
                Snapshot.model_validate(bundle["snapshot"]),
                bundle["actions"],
            )
            self.state["snapshot"] = "restored"

    def merge(self, quotes):
        for k, q in quotes.items():
            if k not in self.quotes or q.at > self.quotes[k].at:
                self.quotes[k] = q

    async def refresh_quotes(self):
        keys = self.keys - {INDEX}
        self.last_rest = time.monotonic()
        data = await self.provider.quotes(keys)
        self.merge(data)
        if data:
            self.state["last_rest"] = datetime.now(IST).isoformat()

    async def frame(self, quotes, marks):
        if time.monotonic() >= self.leased_until:
            return
        self.merge(quotes)
        self.index.update(marks)
        now = datetime.now(IST)
        self.state.update(feed="streaming", last_frame=now.isoformat())
        if (
            self.session
            and self.session.observing(now)
            and self.needs_market_tick(quotes, now)
        ):
            self.background("market", lambda: self.process(datetime.now(IST)), 0)

    def needs_market_tick(self, changed, now):
        # Value fresh updates immediately. Persist at the timer or on an execution/risk event.
        urgent = False
        day = str(self.session.day)
        for name, state in self.book_states.items():
            if state["last_session"] != day or state.get("actions_through") != day:
                continue
            for key in state["orders"].keys() & changed.keys():
                quote = self.quotes[key]
                order = state["orders"][key]
                if quote.fresh(now) and utcstamp(quote.at) > (
                    order["last_quote"] or order["at"]
                ):
                    urgent = True
            if not state["positions"].keys() & changed.keys():
                continue
            view = deepcopy(state)
            epoch = (day, state.get("risk_rearmed_at"))
            last = self.session_peaks.get(name)
            if last and last[:2] == epoch:
                view["peak"] = max(view["peak"], last[2])
            if mark(view, self.quotes, now):
                self.session_peaks[name] = (*epoch, view["peak"])
                urgent |= view["risk"] != state["risk"] or scale(view) < scale(state)
        return urgent

    async def process(self, now):
        async with self.lock:
            if not self.active or time.monotonic() >= self.leased_until:
                return
            session = self.session
            for name in ("paper", "weekly"):
                args = (
                    name,
                    session,
                    self.snapshot,
                    dict(self.quotes),
                    now,
                    self.actions,
                    self.session_peaks.get(name),
                )
                state = await asyncio.to_thread(self.worker.tick, *args)
                if state:
                    self.book_states[name] = state
            if (
                session
                and self.audited_day != session.day
                and all(
                    self.book_states.get(name, {}).get("last_close") == str(session.day)
                    for name in ("paper", "weekly")
                )
            ):
                audits = [
                    await asyncio.to_thread(seal, self.store, name, session.day)
                    for name in ("paper", "weekly")
                ]
                if all(audits):
                    self.audited_day = session.day

    async def fetch_news(self, session, keys):
        articles, outages = await official_news(self.http)
        if keys:
            try:
                articles.extend(await self.provider.news(keys))
            except (httpx.HTTPError, KeyError, ValueError, RuntimeError):
                outages.append("Upstox")
        now = datetime.now(IST)
        result = observe(articles, self.store, now)
        from .journal import Event

        self.worker._change(
            "paper",
            lambda book, events: events.append(
                Event.make("news", now, items=result[:60], unavailable=outages)
            )
            or True,
        )

    async def report(self, session):
        paper = await asyncio.to_thread(seal, self.store, "paper", session.day)
        if paper is None:
            return
        weekly = await asyncio.to_thread(seal, self.store, "weekly", session.day)
        aggregate = {
            "session": str(session.day),
            "monthly_paper": model_evidence(paper),
            "weekly_shadow": model_evidence(weekly) if weekly else None,
        }
        result = await self.research.note(session.day, aggregate)
        self.state["research"] = result["status"]
        if session.week_last:
            await self.research.note(session.day, aggregate, weekly=True)
