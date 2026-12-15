import asyncio
from copy import deepcopy
from datetime import date, datetime, timedelta
import logging
import time

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .calendar import load_session
from .data.benchmarks import collect_benchmarks
from .data.disclosures import observe, official_news
from .data.final_closes import correction_key
from .data.recorder import Recorder
from .data.snapshots import collect
from .data.stream import subscribe
from .data.swing_context import collect_context
from .data.swing_financials import refresh_fundamentals, refresh_tri
from .data.upstox import INDEX, Upstox
from .domain import IST, Snapshot, paise, utcstamp
from .execution.closing import REGISTER, audit_view, finalize, overlay, preview
from .journal import new_book
from .live import publish
from .policy import ADAPTIVE, APPROVAL, FORWARD, HISTORICAL, PAPER_RELEASE, permission
from .protection import thresholds
from .research.audit import model_evidence, seal
from .research.providers import Research, attempt_key, retry_due
from .research.entry_worker import review_close, run_next
from .research.strategies import Strategies
from .research.trials import refresh_session
from .risk import mark, scale
from .signals.breakout import from_rows, history_profile, session_view
from .signals.swing import MONTHLY, SWING, TECHNICAL, evaluate, is_swing, targets
from .store import identity
from .worker import BOOKS, PortfolioWorker

log = logging.getLogger(__name__)
REPORT_DELAY = timedelta(hours=2, minutes=30)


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
        self.swing_prices = None
        self.swing_context = {}
        self.swing_views = {}
        self.strategies = None
        self.official = ([], [])
        self.minute_bars = {}
        self.volume_profiles = {}
        self.earnings = {}
        self.intraday_view = {}
        self.intraday_view_at = None
        self.archive_done = False
        self.recorder = Recorder(settings.recording_dir if settings.single_paper else "", settings.hosted)
        self.state["recorder"] = self.recorder.status
        self.auction_keys = None
        self.roster_evidence = {}
        self.bands = {}
        self.recorded_snapshot = None
        self.recorded_context = None
        self.official_preview = None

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
        try:
            await asyncio.to_thread(self.recorder.flush)
        except Exception:
            log.warning("Unflushed market evidence at shutdown")
        if self.owns_http:
            await self.http.aclose()
        if self.store:
            self.store.close()

    def connect(self):
        if self.store is None:
            self.store = self.settings.open_store()
        self.worker = PortfolioWorker(self.store, self.settings.capital, forward=True,
                                      single_paper=self.settings.single_paper)
        self.strategies = Strategies(self.store)
        self.research = Research(
            self.http,
            {
                "groq": self.settings.groq,
                "gemini": self.settings.gemini,
                "freemodel": self.settings.freemodel,
            },
            self.store,
        )
        for name in ("paper",) if self.settings.single_paper else ("paper", "weekly"):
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
        try:
            self.recorder.prepare()
        except Exception as exc:
            self.state["errors"]["recorder"] = type(exc).__name__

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
            if self.recorder.due:
                self.background("recorder", lambda: asyncio.to_thread(self.recorder.flush), 1)
            if self.settings.review_after_close and self.session and self.session.day == now.date() and now >= self.session.closes + REPORT_DELAY:
                self.background("entry-review", lambda: review_close(self.research, self.settings, now), 300)
            if self.settings.single_paper and self.recorder.status.get("verified"):
                # Sealed sessions only. The replay runs in a low-priority process
                # with no control or order permissions, even during the next open.
                self.background("entry-replay", lambda: run_next(
                    self.research, self.recorder.root, self.settings.capital, now, settings=self.settings), 300)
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
                self.swing_prices = None
                self.swing_views.clear()
                self.official = ([], [])
                self.minute_bars.clear()
                self.bands.clear()
                self.recorded_context = self.recorded_snapshot = self.auction_keys = None
                self.roster_evidence = {}
                self.volume_profiles.clear()
                self.index.clear()
                self.earnings = {}
                self.intraday_view = {}
                self.intraday_view_at = None
                self.swing_context = await asyncio.to_thread(
                    lambda: self.store.read("swing-context")[1] or {}
                )
                for field in ("last_frame", "last_rest", "holdings_feed", "session",
                              "review_progress", "report_progress", "report_due"):
                    self.state.pop(field, None)
                self.state.update(snapshot="waiting", feed="idle")
            if self.session is None or not self.session.observing(now):
                self.background("research-recovery", lambda: self.recover_reports(now), 15 * 60)
                if self.settings.single_paper:
                    self.background("official-prices", lambda: self.close_evidence(now), 15 * 60)
            if self.session is None:
                self.state.update(worker="exchange closed", feed="idle")
                self.state["last_cycle"] = now.isoformat()
                self.state["errors"].pop("cycle", None)
                return
            session = self.session
            self.state["session"] = session.model_dump(mode="json")
            self.state["report_due"] = (session.closes + REPORT_DELAY).isoformat()
            if now < session.opens - timedelta(hours=1):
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
            if self.settings.single_paper and now < session.closes and self.recorder.session != session:
                if self.recorder.root and not self.recorder.status.get("verified"):
                    self.background("recorder-prepare", lambda: asyncio.to_thread(self.recorder.prepare), 300)
                self.recorder.begin(session, self.auction_keys, defer_pending=True)
                if self.recorder.session == session:
                    self.recorder.note(datetime.now(IST), "session", session.model_dump(mode="json"))
            if (self.settings.single_paper and self.recorder.session is None and self.recorder.status.get("verified")
                    and session.closes + timedelta(minutes=5) <= now < session.closes + timedelta(hours=1)):
                self.background("resume-tape", lambda: asyncio.to_thread(
                    self.recorder.resume_for_seal, session, now), 300)
            held = await asyncio.to_thread(self.held_keys)
            if now < session.closes + timedelta(minutes=60) and (
                not self.snapshot or self.snapshot.issues(session, now, held)
                or self.swing_prices is None
            ):
                self.background("snapshot", lambda: self.prepare(session), 90)
            if now < session.opens - timedelta(minutes=30):
                self.state["worker"] = "preparing prior-session market data"
                self.state["last_cycle"] = now.isoformat()
                return
            if not self.settings.single_paper and now < session.opens + timedelta(minutes=15):
                await asyncio.to_thread(self.strategies.enroll, session, now)
            if self.settings.single_paper and self.snapshot and now < session.closes:
                self.background("signal-history", lambda: self.prepare_volume(session), 60)
                self.background("earnings-calendar", lambda: self.refresh_earnings(session), 5 * 60)
            if now < session.closes + timedelta(minutes=5):
                self.background(
                    "disclosures", lambda: self.collect_disclosures(session), 15 * 60
                )
                self.background(
                    "fundamentals", lambda: self.collect_fundamentals(session), 30 * 60
                )
            if session.observing(now):
                # The stream can advance during the database reads above.
                observed_at = datetime.now(IST)
                self.state["holdings_feed"] = {
                    "total": len(held),
                    "fresh": sum(
                        k in self.quotes and self.quotes[k].fresh(observed_at) for k in held
                    ),
                }
                targets = held | (
                    {r.member.key for r in self.snapshot.rows[:35]}
                    if self.snapshot
                    else set()
                )
                news_keys = targets - {INDEX}
                targets.add(INDEX)
                if self.settings.single_paper and self.snapshot:
                    targets.update(row.member.key for row in self.snapshot.rows)
                    self.background("signal-backfill", lambda: self.recover_minutes(session), 45)
                else:
                    targets.update(self.swing_quote_targets(now))
                if targets != self.keys:
                    self.keys = targets
                    if "stream" in self.tasks:
                        self.tasks["stream"].cancel()
                self.background(
                    "stream",
                    lambda: subscribe(self.provider, set(self.keys), self.frame,
                                      include_bars=self.settings.single_paper),
                    2,
                )
                if time.monotonic() >= self.last_rest + 15:
                    self.background("quotes", self.refresh_quotes, 12)
                self.background(
                    "news", lambda: self.fetch_news(session, news_keys), 15 * 60
                )
            elif "stream" in self.tasks:
                self.tasks["stream"].cancel()
                self.state["feed"] = "closed"
            if now >= session.closes + REPORT_DELAY:
                self.background("research", lambda: self.report(session), 15 * 60)
            await self.process()
            self.state["last_cycle"] = now.isoformat()
            self.state["errors"].pop("cycle", None)
        except Exception as exc:
            self.state["worker"] = "waiting for recovery"
            self.state["errors"]["cycle"] = type(exc).__name__
            log.warning("Cycle unavailable (%s)", type(exc).__name__)

    def held_keys(self):
        result = set()
        running = ("paper",) if self.settings.single_paper else self.running_books(self.strategies.read())
        for name in running:
            _, book = self.store.read(name)
            if book:
                result.update(book["positions"])
                result.update(book["orders"])
        return result

    @staticmethod
    def running_books(registry, transition=None):
        running = {"paper", "weekly"}
        trial = registry.get("trial", {})
        if trial:
            running.add("momentum-reference")
        if trial.get("status") == "collecting":
            running.add("swing")
            if trial.get("needs_technical", trial["version"] == SWING):
                running.add("swing-technical")
        if registry.get("previous") or (transition and transition["action"] == "promotion"):
            running.add("previous-paper")
        return running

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
        self.swing_prices = await asyncio.to_thread(self.store.get, "swing-prices/" + snap.id)
        await asyncio.to_thread(self.load_roster, snap)
        self.swing_views.clear()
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
            self.swing_prices = self.store.get("swing-prices/" + key)
            self.load_roster(self.snapshot)
            self.swing_views.clear()

    def load_roster(self, snap):
        roster = self.store.get(f"nifty500/{snap.day}") or {}
        if self.snapshot != snap:
            return
        self.auction_keys = set(roster["auction_keys"]) if roster.get("auction_keys") else None
        self.recorder.auction_keys = self.auction_keys
        self.roster_evidence = {key: roster.get(key) for key in (
            "observed", "source", "roster_sha256", "instrument_sha256", "members", "auction_keys")}

    async def close_evidence(self, now):
        self.state["official_closes"] = await finalize(self.store, self.http, now)
        self.official_preview = await asyncio.to_thread(preview, self.store, self.settings.basis)
        register = (await asyncio.to_thread(self.store.read, REGISTER))[1] or {}
        days = register.get("days", {})
        if not days:
            return
        day = max(days)
        close = days[day]
        if not close.get("prior"):
            return
        try:
            benchmarks = await collect_benchmarks(self.http, self.store, date.fromisoformat(day),
                                                  date.fromisoformat(close["prior"]))
        except ValueError as exc:
            if str(exc) not in ("Missing official fund observations", "AMFI direct growth NAV unavailable"):
                raise
            self.state["benchmark_pending"] = {"day": day, "reason": "Waiting for the official fund NAV"}
            return
        self.state.pop("benchmark_pending", None)
        if not self.recorder.status.get("verified"):
            return
        record = await asyncio.to_thread(self.store.get, "official-record/" + close["id"])
        files = await asyncio.to_thread(self.store.get, "nse-final-close/" + day)
        if record and (files or {}).get("evidence") != record["evidence"]:
            files = await asyncio.to_thread(self.store.get, correction_key(day, record["evidence"]))
        if not record or not files or files.get("evidence") != record["evidence"]:
            return
        recorded = await asyncio.to_thread(self.recorder.finalize, day, datetime.now(IST), {
            "day": day, **benchmarks, "evidence": files["evidence"],
            "closes": {k: v[4] for k, v in files["cash"].items() if v[4] > 0},
        })
        if recorded:
            self.background("private-evaluation", lambda: asyncio.to_thread(
                refresh_session, self.store, self.recorder.root, day, self.settings.capital), 15 * 60)

    def merge(self, quotes):
        for k, q in quotes.items():
            if q.upper and q.lower:
                self.bands[k] = (q.lower, q.upper)
            if k in self.bands and not (q.lower and q.upper):
                low, high = self.bands[k]
                q = quotes[k] = q.model_copy(update={"lower": low, "upper": high})
            if k not in self.quotes or q.at > self.quotes[k].at:
                self.quotes[k] = q

    async def refresh_quotes(self):
        keys = self.keys - {INDEX}
        self.last_rest = time.monotonic()
        data = {}
        ordered = sorted(keys)
        for offset in range(0, len(ordered), 100):
            batch = await self.provider.quotes(set(ordered[offset:offset + 100]))
            if time.monotonic() >= self.leased_until:
                return
            self.merge(batch)
            self.recorder.market(datetime.now(IST), batch, {})
            data.update(batch)
        if data:
            now = datetime.now(IST)
            self.state["last_rest"] = now.isoformat()
            if self.session and self.session.observing(now) and (
                self.session.window(now) or self.needs_market_tick(data, now)
            ):
                self.background("market", self.process, 0)

    async def frame(self, quotes, marks, bars=None):
        if time.monotonic() >= self.leased_until:
            return
        self.merge(quotes)
        self.index.update({k: v for k, v in marks.items() if k not in self.index or v[0] > self.index[k][0]})
        now = datetime.now(IST)
        self.recorder.market(now, quotes, marks)
        if bars and self.session:
            for key, rows in bars.items():
                self.merge_minutes(key, rows, self.session, now)
        self.state.update(feed="streaming", last_frame=now.isoformat())
        if (
            self.session
            and self.session.observing(now)
            and self.needs_market_tick(quotes, now)
        ):
            self.background("market", self.process, 0)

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
            if self.settings.single_paper:
                for key in state["positions"].keys() & changed.keys():
                    position = state["positions"][key]
                    q = self.quotes[key]
                    if q.fresh(now):
                        bid = paise(q.bid)
                        plan = position.get("breakout") or {}
                        stop = plan.get("stop", position.get("inherited_stop", 0))
                        urgent |= (bid <= stop or (not plan.get("trailing_only") and "target" in plan
                                                   and bid >= plan["target"])
                                   or bool(plan and not plan.get("trail") and bid >= plan["entry"] + plan["risk"]))
            view = deepcopy(state)
            epoch = (day, state.get("risk_rearmed_at"))
            last = self.session_peaks.get(name)
            if last and last[:2] == epoch:
                view["peak"] = max(view["peak"], last[2])
            if mark(view, self.quotes, now):
                self.session_peaks[name] = (*epoch, view["peak"])
                urgent |= view["risk"] != state["risk"] or scale(view) < scale(state)
                if state.get("strategy") == ADAPTIVE:
                    limits = thresholds(view)
                    urgent |= limits["daily_halt"] or limits["emergency"] or (
                        limits["risk_scale"] < thresholds(state)["risk_scale"])
        return urgent

    def view(self, now, version, changes=()):
        if not is_swing(version):
            return None
        key = (version, tuple(changes))
        if key not in self.swing_views:
            self.swing_views[key] = evaluate(
                self.snapshot, self.swing_prices, self.swing_context, now, version, changes
            )
        return self.swing_views[key]

    def swing_quote_targets(self, now):
        result = set()
        for state in self.book_states.values():
            view = self.view(now, state.get("strategy", MONTHLY), state.get("strategy_changes", []))
            if view:
                result.update(row.member.key for row in targets(view, state))
        trial = self.view(now, SWING)
        if trial:
            result.update(row.member.key for row in trial["snapshot"].rows[:35])
        swing_book = self.book_states.get("swing")
        if swing_book:
            active = self.book_states.get("paper", {})
            parent = self.view(
                now, TECHNICAL if active.get("strategy", MONTHLY) == MONTHLY else active["strategy"],
                active.get("strategy_changes", []),
            )
            if parent:
                result.update(row.member.key for row in targets(parent, swing_book))
        return result

    def load_context(self):
        self.swing_context = self.store.read("swing-context")[1] or {}
        self.swing_views.clear()

    async def collect_disclosures(self, session):
        articles, outages = await official_news(self.http)
        if session == self.session:
            self.official = articles, outages
        await collect_context(
            self.http, self.store, session, self.settings.gemini, articles, outages
        )
        if session == self.session:
            await asyncio.to_thread(self.load_context)

    async def collect_fundamentals(self, session):
        await refresh_fundamentals(self.http, self.store, session)
        if session == self.session:
            await asyncio.to_thread(self.load_context)

    async def process(self, now=None):
        async with self.lock:
            if not self.active or time.monotonic() >= self.leased_until:
                return
            session = self.session
            if not session:
                return
            if self.settings.single_paper:
                await self.process_paper(session, now)
                return
            now_state = await asyncio.to_thread(self.strategies.read)
            pending = now_state.get("transition")
            paper = await asyncio.to_thread(self.read_book, "paper") if pending else None
            if pending and paper.get("strategy_transition") == pending["id"]:
                now_state = await asyncio.to_thread(self.strategies.finish, now or datetime.now(IST))
                pending = now_state.get("transition")
            decision_at = now or datetime.now(IST)
            candidate = (
                await asyncio.to_thread(self.strategies.prepare_transition, session, decision_at)
                if pending and session.window(decision_at) else None
            )
            # Reserve the same prices and clock for all books. The worker must
            # never compare a quote that arrived during earlier I/O to an old time.
            decision_at = now or datetime.now(IST)
            quotes = dict(self.quotes)
            trial = now_state.get("trial", {})
            running = self.running_books(now_state, candidate)
            for name in self.book_states.keys() - running:
                self.book_states.pop(name, None)
            for name in (book for book in BOOKS if book in running):
                state = self.book_states.get(name)
                reseeded = (
                    name in {"swing", "swing-technical"}
                    and (state or {}).get("strategy_track") != trial.get("track")
                )
                if state is None or reseeded or (candidate and name == "previous-paper"):
                    state = await asyncio.to_thread(self.read_book, name)
                if not state:
                    continue
                if name == "previous-paper" and pending and pending["action"] == "promotion":
                    applied = self.book_states.get("paper", {}).get("strategy_transition")
                    staged = state.get("strategy_track", "").startswith(pending["id"] + "/")
                    if staged and applied != pending["id"]:
                        self.book_states.pop(name, None)
                        continue
                actual = state.get("strategy", MONTHLY)
                changes = state.get("strategy_changes", [])
                transition = candidate if name == "paper" else None
                version = transition["version"] if transition else actual
                selected_changes = transition["changes"] if transition else changes
                swing = self.view(decision_at, version, selected_changes)
                if swing and name == "swing":
                    needs_technical = now_state.get("trial", {}).get("needs_technical", version == SWING)
                    parent = TECHNICAL if needs_technical else now_state.get("active", MONTHLY)
                    parent_changes = () if needs_technical else now_state.get("changes", [])
                    swing = {**swing, "comparison": self.view(decision_at, parent, parent_changes)}
                args = (
                    name,
                    session,
                    self.snapshot,
                    quotes,
                    decision_at,
                    self.actions,
                    self.session_peaks.get(name),
                )
                state = await asyncio.to_thread(
                    self.worker.tick, *args, strategy=version if is_swing(version) or transition else None,
                    swing=swing, transition=transition,
                )
                if transition and state.get("strategy_transition") != transition["id"]:
                    state = await asyncio.to_thread(
                        self.worker.tick, *args, swing=self.view(decision_at, actual, changes)
                    )
                elif transition:
                    await asyncio.to_thread(self.strategies.finish, decision_at)
                if state:
                    self.book_states[name] = state
            self.state["review_progress"] = {
                name: {field: gate.get(field) for field in ("state", "due", "closes", "recovery_closes")}
                for name, state in self.book_states.items()
                if is_swing(state.get("strategy", ""))
                and (gate := state.get("review_gate")) and gate.get("day") == str(session.day)
            }
            if (
                session
                and self.audited_day != session.day
                and all(
                    self.book_states.get(name, {}).get("last_close") == str(session.day)
                    for name in self.book_states
                )
            ):
                audits = [
                    await asyncio.to_thread(seal, self.store, name, session.day)
                    for name in self.book_states
                ]
                if all(audits):
                    self.audited_day = session.day

    def read_book(self, name):
        return self.store.read(name)[1]

    def merge_minutes(self, key, rows, session, now, *, recover=False):
        if session != self.session:
            return
        target = self.minute_bars.setdefault(key, {})
        accepted = []
        for row in rows:
            if not session.opens <= row.at < session.closes or row.at + timedelta(minutes=1) > now:
                continue
            if row.at.second or row.at.microsecond:
                continue
            if (recover and row.at in target) or target.get(row.at) == row:
                continue
            target[row.at] = row
            accepted.append(row)
        if accepted:
            self.recorder.market(now, {}, {}, {key: accepted})

    async def prepare_volume(self, session):
        for row in self.snapshot.rows:
            if session != self.session or datetime.now(IST) >= session.closes:
                break
            key = row.member.key
            if key in self.volume_profiles:
                continue
            asset = f"signal-volume/v2/{session.prior}/{key}"
            record = await asyncio.to_thread(self.store.get, asset)
            if record is None:
                try:
                    candles = await self.provider.signal_history(key, session.prior)
                    record = history_profile(candles, session)
                except (httpx.HTTPError, ValueError, RuntimeError):
                    continue
                await asyncio.to_thread(self.store.put, asset, record)
            if session == self.session:
                self.volume_profiles[key] = record
                self.recorder.note(datetime.now(IST), "profile", {"key": key, "profile": record})

    async def recover_minutes(self, session):
        for key in tuple(self.keys - {INDEX}):
            now = datetime.now(IST)
            if session != self.session or not session.observing(now):
                break
            count = int((min(now, session.closes) - session.opens).total_seconds() // 60)
            current = self.minute_bars.get(key, {})
            if count < 2 or all(
                session.opens + timedelta(minutes=i) in current for i in range(count - 1)
            ):
                continue
            try:
                rows = await self.provider.current_minutes(key, 1)
            except (httpx.HTTPError, ValueError, RuntimeError):
                continue
            self.merge_minutes(key, from_rows(rows), session, datetime.now(IST), recover=True)

    async def refresh_earnings(self, session):
        tomorrow = session.day + timedelta(days=1)
        hours = await asyncio.to_thread(self.store.get, f"nse-hours/{tomorrow}")
        next_open = bool((hours or {}).get("hours")) and tomorrow.weekday() < 5
        from .data.swing_financials import NSE_HEADERS
        route = "https://www.nseindia.com/api/event-calendar"
        headers = {**NSE_HEADERS, "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-event-calendar"}
        params = {"index": "equities", "from_date": session.day.strftime("%d-%m-%Y"),
                  "to_date": tomorrow.strftime("%d-%m-%Y")}
        reply = await self.http.get(route, params=params, headers=headers, timeout=10, follow_redirects=False)
        # NSE moved this endpoint to .in. Keep the original date range and
        # use the known exchange host even if the redirect omits its query.
        if reply.is_redirect or reply.status_code in (401, 403):
            reply = await self.http.get(route.replace(".com", ".in"), params=params,
                                        headers=headers, timeout=10, follow_redirects=False)
        reply.raise_for_status()
        rows = reply.json()
        if not isinstance(rows, list):
            raise ValueError("NSE board meeting schedule unavailable")
        symbols = set()
        for row in rows:
            at = datetime.strptime(row["date"], "%d-%b-%Y").date()
            purpose = (str(row.get("purpose", "")) + " " + str(row.get("bm_desc", ""))).lower()
            if at in {session.day, tomorrow} and any(s in purpose for s in ("result", "earnings")):
                symbols.add(row["symbol"])
        if session == self.session:
            self.earnings = {"tomorrow": next_open, "earnings_known": True, "at": datetime.now(IST),
                             "earnings": [r.member.key for r in self.snapshot.rows if r.member.symbol in symbols]}

    async def process_paper(self, session, now):
        records = await asyncio.to_thread(self.store.read_many, (APPROVAL, FORWARD, HISTORICAL, PAPER_RELEASE, REGISTER,
                                                                 "live-account", "operator-mode"))
        approval = permission(records, self.settings.capital)
        decision_at = now or datetime.now(IST)
        if not self.archive_done and not await asyncio.to_thread(self.finish_cutover, session, decision_at):
            return
        decision_at = now or datetime.now(IST)
        quotes = dict(self.quotes)
        swing = self.view(decision_at, SWING)
        calendar = self.earnings
        if calendar and decision_at - calendar["at"] > timedelta(minutes=15):
            calendar = {}
        if (self.intraday_view_at is None or decision_at - self.intraday_view_at >= timedelta(seconds=4)
                or decision_at.minute // 5 != self.intraday_view_at.minute // 5):
            self.intraday_view = session_view(
                session, decision_at, self.minute_bars, self.volume_profiles,
                self.swing_prices, self.index, swing, calendar,
            )
            self.intraday_view_at = decision_at
        intraday = {**self.intraday_view, "swing": swing, "calendar": calendar}
        heartbeat = records["live-account"][1]
        if (heartbeat and (heartbeat.get("ready") or (records["operator-mode"][1] or {}).get("mode") == "live")
                and 0 <= (decision_at - datetime.fromisoformat(heartbeat["at"])).total_seconds() <= 45):
            self.background("broker-inputs", lambda: asyncio.to_thread(
                publish, self.store, session, self.snapshot, intraday, decision_at, quotes), 1)
        if self.recorder.session == session and decision_at < session.closes + timedelta(minutes=5):
            if self.snapshot and self.swing_prices and self.snapshot.id != self.recorded_snapshot:
                self.recorder.note(decision_at, "inputs", {
                    "snapshot": self.snapshot.model_dump(mode="json"), "roster": self.roster_evidence,
                    "actions": self.actions, "prices": self.swing_prices})
                self.recorded_snapshot = self.snapshot.id
            if self.recorded_context is not self.swing_context:
                context = {k: self.swing_context.get(k) for k in (
                    "events", "fundamentals", "session_closes", "macro", "last_poll", "coverage")
                    if k in self.swing_context}
                self.recorder.note(decision_at, "context", context, unique=True)
                self.recorded_context = self.swing_context
            self.recorder.note(decision_at, "calendar", calendar, unique=True)
            self.recorder.note(decision_at, "decision")
        recording_ok = self.recorder.status["state"] == "recording" and self.recorder.session == session
        state = await asyncio.to_thread(
            self.worker.tick, "paper", session, self.snapshot, quotes, decision_at,
            self.actions, self.session_peaks.get("paper"), swing=swing, intraday=intraday,
            prices=self.swing_prices, approval=approval, forward_result=records[FORWARD][1],
            official=(records[REGISTER][1] or {}).get("days"), auction_keys=self.auction_keys,
            recording_ok=recording_ok,
        )
        if state:
            self.book_states["paper"] = state
            if state["last_close"] == str(session.day) and self.audited_day != session.day:
                audit = await asyncio.to_thread(seal, self.store, "paper", session.day)
                if audit:
                    self.audited_day = session.day
                    self.next_try.pop("official-prices", None)
                    self.recorder.note(datetime.now(IST), "session_end",
                                       {"day": str(session.day), "dropped": self.recorder.status["dropped"]},
                                       unique=True)
                    self.background("official-prices", lambda: self.close_evidence(datetime.now(IST)), 15 * 60)

    def finish_cutover(self, session, now):
        # A release between the exchange close and the scheduled seal can
        # finish the prior ledgers' closes without scheduling legacy orders.
        day = str(session.day)
        if session.opens <= now < session.closes:
            return True
        existing = self.store.read_many(BOOKS)
        pending = {
            name: state for name, (_, state) in existing.items()
            if state and state["cadence"] != "signals"
            and not state.get("archived_at") and state["last_session"] == day
            and state["last_close"] != day
        }
        if pending and session.closes <= now < session.closes + timedelta(hours=1):
            return False
        if pending and now >= session.closes + timedelta(hours=1):
            prior_worker = PortfolioWorker(self.store, self.settings.capital, forward=True)
            for name, state in pending.items():
                swing = self.view(now, state.get("strategy", MONTHLY), state.get("strategy_changes", []))
                prior_worker.tick(name, session, self.snapshot, {}, now, self.actions, swing=swing)
                seal(self.store, name, session.day)
        self.worker.archive(now)
        self.archive_done = True
        return True

    async def fetch_news(self, session, keys):
        articles, outages = map(list, self.official)
        if keys:
            try:
                articles.extend(await self.provider.news(keys))
            except (httpx.HTTPError, KeyError, ValueError, RuntimeError):
                outages.append("Upstox")
        now = datetime.now(IST)
        result = await asyncio.to_thread(observe, articles, self.store, now)
        from .journal import Event

        await asyncio.to_thread(
            self.worker._change,
            "paper",
            lambda book, events: events.append(
                Event.make("news", now, items=result[:60], unavailable=outages)
            )
            or True,
        )

    async def recover_reports(self, now):
        if self.settings.single_paper:
            return  # Sealed entry replays handle the backlog without provider calls.
        closes = await asyncio.to_thread(self.store.events, "paper", "close", 10)
        days = {row["day"]: row for row in closes if row["day"] < str(now.date())}
        keys = [(day, role) for day in days for role in ("daily", "weekly")]
        notes = await asyncio.to_thread(self.store.get_many, [f"research/{day}/{role}" for day, role in keys])
        missing = [(day, role) for day, role in keys if f"research/{day}/{role}" not in notes]
        attempts = await asyncio.to_thread(self.store.read_many, [attempt_key(day, role) for day, role in missing])
        for day, row in days.items():
            due = {
                role for role in ("daily", "weekly")
                if (day, role) in missing and retry_due(attempts[attempt_key(day, role)][1], now)
            }
            if not due or (due == {"weekly"} and row.get("week_last") is False):
                continue
            session = await load_session(date.fromisoformat(day), self.provider, self.store)
            if session and ("daily" in due or session.week_last):
                await self.report(session, historical=True)
                break

    async def report(self, session, *, historical=False):
        paper = await asyncio.to_thread(seal, self.store, "paper", session.day)
        if paper is None:
            return
        if self.settings.single_paper:
            paper = await asyncio.to_thread(self.final_audit, paper)
        weekly = None if self.settings.single_paper else await asyncio.to_thread(seal, self.store, "weekly", session.day)
        registry = {} if self.settings.single_paper else await asyncio.to_thread(self.strategies.read)
        if not historical and (self.settings.single_paper or registry.get("trial")):
            try:
                await refresh_tri(self.http, self.store, session.day, session.prior)
            except (httpx.HTTPError, ValueError, KeyError, TimeoutError):
                self.state["errors"]["benchmark"] = "Nifty 500 TRI unavailable"
            else:
                self.state["errors"].pop("benchmark", None)
        now = datetime.now(IST)
        if not historical and not self.settings.single_paper:
            await asyncio.to_thread(self.strategies.assess, now)
            registry = await asyncio.to_thread(self.strategies.read)
        swing = None if self.settings.single_paper else await asyncio.to_thread(seal, self.store, "swing", session.day)
        technical = None if self.settings.single_paper else await asyncio.to_thread(seal, self.store, "swing-technical", session.day)
        aggregate = {
            "session": str(session.day),
            "active_paper_strategy": paper.get("strategy") or MONTHLY,
            "monthly_paper": model_evidence(paper),
            "weekly_shadow": model_evidence(weekly) if weekly else None,
            "swing": model_evidence(swing) if swing else None,
            "technical_shadow": model_evidence(technical) if technical else None,
            "experiment": None if historical else registry.get("score"),
        }
        if self.settings.single_paper:
            # The two independent entry reviews replace the older one-off
            # swing prompt. Never charge for a third daily model call.
            result = await asyncio.to_thread(self.store.get, f"research/{session.day}/daily")
            if not result:
                result = {"status": "awaiting replay" if self.settings.review_after_close else "offline comparisons"}
        else:
            result = await self.research.note(session.day, aggregate)
        current = not historical and self.session == session
        if current:
            self.state["research"] = result["status"]
            self.state.setdefault("report_progress", {})["daily"] = result["status"]
        if session.week_last:
            monday = session.day - timedelta(days=session.day.weekday())
            summaries = []
            for offset in range((session.day - monday).days + 1):
                day = monday + timedelta(days=offset)
                record = await asyncio.to_thread(self.research_evidence, "paper", day)
                key = f"nse-hours/{day}"
                hours = await asyncio.to_thread(self.store.get, key)
                if not record and hours is None and self.settings.upstox:
                    try:
                        hours = {"hours": await self.provider.hours(day)}
                        await asyncio.to_thread(self.store.put, key, hours)
                    except (httpx.HTTPError, KeyError, ValueError, RuntimeError):
                        hours = None
                if record or hours is None or hours.get("hours"):
                    note = await asyncio.to_thread(self.store.get, f"research/{day}/daily") or {}
                    summary_weekly = None if self.settings.single_paper else await asyncio.to_thread(self.research_evidence, "weekly", day)
                    summary_swing = None if self.settings.single_paper else await asyncio.to_thread(self.research_evidence, "swing", day)
                    summaries.append({
                        "session": str(day), "main_paper" if self.settings.single_paper else "monthly_paper": self.week_evidence(record),
                        "status": "sealed" if record else "missing_close" if hours else "calendar_unavailable",
                        "weekly_shadow": self.week_evidence(summary_weekly),
                        "swing": self.week_evidence(summary_swing),
                        "daily_proposal": note.get("proposal"),
                    })
            if self.settings.single_paper:
                # The weekly summary is arithmetic and needs no extra model request.
                returns = [r["main_paper"]["net_return_pct"] for r in summaries
                           if (r.get("main_paper") or {}).get("net_return_pct") is not None]
                review = {"day": str(session.day), "provider": "Journal", "model": "Weekly summary",
                          "status": "available", "role": "weekly",
                          "text": f"{len(returns)} finalized sessions, {sum(x > 0 for x in returns)} profitable."}
                key = f"research/{session.day}/weekly"
                if returns and len(returns) == len(summaries) and not await asyncio.to_thread(self.store.get, key):
                    await asyncio.to_thread(self.store.put, key, review)
            else:
                review = await self.research.note(
                    session.day, {
                        **aggregate, "week_start": str(monday), "sessions": summaries,
                        "registered_attempts": [] if historical else registry.get("attempted", []),
                    }, weekly=True
                )
            if current:
                self.state.setdefault("report_progress", {})["weekly"] = review["status"]
            if not historical and review["status"] == "available" and not self.settings.single_paper:
                await asyncio.to_thread(self.strategies.accept_proposal, review, now)

    def final_audit(self, audit):
        if not audit:
            return None
        register = self.store.read(REGISTER)[1]
        row = next((r for r in self.store.events("paper", "close", 260) if r["day"] == audit["day"]), None)
        if row and register:
            close = overlay([row], register, self.settings.capital)[0]
            if close["finalized"]:
                return audit_view(audit, close)
        return {**audit, "net_pnl_paise": None, "gross_pnl_paise": None, "net_return_pct": None,
                "marks": "official close pending"}

    def research_evidence(self, book, day):
        record = self.store.get(f"session-audit/{book}/{day}")
        if self.settings.single_paper and book == "paper":
            record = self.final_audit(record)
        return model_evidence(record) if record else None

    @staticmethod
    def week_evidence(record):
        if not record:
            return None
        keys = ("observed", "strategy", "submitted", "filled_orders", "partially_filled_orders",
                "unfilled_orders", "cancelled", "net_return_pct", "exposure_pct", "fill_fees_pct",
                "changed_decisions", "event_reductions", "cash_reconciled")
        return {key: record.get(key) for key in keys}
