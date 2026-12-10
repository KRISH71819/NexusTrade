from copy import deepcopy
from datetime import date, datetime, timedelta
import json
import time

import httpx
import pytest

from nexus_next.api import create_app
from nexus_next.data.swing_context import explicit_event, validate_event
from nexus_next.data.swing_financials import quarterly_facts, refresh_tri
from nexus_next.domain import IST, utcstamp
from nexus_next.journal import Event, new_book
from nexus_next.live import mode_state
from nexus_next.research.replay import example_quotes
from nexus_next.research.strategies import Strategies, comparison
from nexus_next.signals.swing import MONTHLY, SWING, TECHNICAL, evaluate, price_inputs
from nexus_next.settings import Settings
from nexus_next.worker import PortfolioWorker


def event(key, kind, published, *, seen=None, identifier=None):
    return {
        "id": identifier or kind,
        "incident": f"{key}/{kind}",
        "kind": kind,
        "instrument": key,
        "sector": None,
        "published": published.isoformat(),
        "first_seen": (seen or published).isoformat(),
        "verified_at": (seen or published).isoformat(),
        "source": "NSE",
        "url": "https://nsearchives.nseindia.in/corporate/evidence.pdf",
        "evidence": "The company has cut its guidance for the year.",
    }


def market_fixture(inputs):
    session, snap, history = inputs
    return session, snap, history, price_inputs(snap, history, next(iter(history.values())))


def test_confirmed_news_moves_a_candidate_and_late_news_cannot(rig, inputs):
    store, worker, _, now = rig
    session, snap, history, prices = market_fixture(inputs)
    key = snap.rows[12].member.key
    prices["rows"][key]["close"] = prices["rows"][key]["sma50"] + 2
    prior_close = session.closes - (session.day - session.prior)
    prices["rows"][key]["confirmations"][str(session.prior)] = [True, 1.6]
    positive = event(key, "guidance_raise", prior_close - timedelta(hours=2))
    late_cut = event(key, "guidance_cut", prior_close, seen=now + timedelta(seconds=1))
    inputs = {"events": [positive, late_cut], "session_closes": {str(session.prior): prior_close.isoformat()}}
    technical = evaluate(snap, prices, inputs, now, TECHNICAL)
    full = evaluate(snap, prices, inputs, now, SWING)
    old = next(row for row in technical["snapshot"].rows if row.member.key == key)
    new = next(row for row in full["snapshot"].rows if row.member.key == key)
    assert new.score - old.score == pytest.approx(0.10)
    assert not full["rows"][key]["entry_block"]
    assert full["rows"][key]["event"]["id"] == positive["id"]
    after = evaluate(snap, prices, inputs, now + timedelta(seconds=2), SWING)
    assert after["rows"][key]["event_block"]
    assert not after["rows"][key]["entry_block"].startswith("Prior close")
    quotes = example_quotes(history, now + timedelta(seconds=2))
    assert store.commit("swing", 0, {**new_book(100_000_000, "monthly"), "strategy": SWING}, [])
    worker.tick("swing", session, snap, quotes, now + timedelta(seconds=2),
                strategy=SWING, swing={**after, "comparison": technical})
    assert key not in store.read("swing")[1]["orders"]


def test_missing_or_stale_prices_and_stale_global_context(rig, inputs):
    store, worker, _, now = rig
    session, snap, history, prices = market_fixture(inputs)
    prices["nifty_adjusted"] = prices["nifty_sma50"] + 1
    stale = (now.date() - timedelta(days=5)).isoformat()
    data = {"macro": {
        "sp500": {"day": stale, "change": -0.05, "first_seen": now.isoformat()},
        "india_vix": {"day": str(session.prior), "change": 0.15, "first_seen": now.isoformat()},
    }}
    view = evaluate(snap, prices, data, now, SWING)
    assert view["market"]["buy_scale"] == 1
    quotes = example_quotes(history, now - timedelta(minutes=1))
    assert store.commit("swing", 0, {**new_book(100_000_000, "monthly"), "strategy": SWING}, [])
    state = worker.tick("swing", session, snap, quotes, now, strategy=SWING, swing=view)
    assert state["review_gate"]["state"] == "quotes"
    assert not state["orders"]


@pytest.mark.parametrize(("name", "strategy"), [("swing", SWING), ("swing-technical", TECHNICAL)])
def test_paper_swing_recovers_late_once_with_fresh_quotes(rig, inputs, name, strategy):
    store, worker, _, now = rig
    session, snap, history, prices = market_fixture(inputs)
    for row in prices["rows"].values():
        row["close"] = row["sma50"] + 1
    assert store.commit(name, 0, {**new_book(100_000_000, "monthly"), "strategy": strategy}, [])
    first = worker.tick(name, session, snap, {}, now, swing=evaluate(snap, prices, {}, now, strategy))
    assert first["review_gate"]["state"] == "quotes" and not first["orders"]

    late = session.review_closes + timedelta(minutes=20)
    view = evaluate(snap, prices, {}, late, strategy)
    stale = worker.tick(name, session, snap, example_quotes(history, now), late, swing=view)
    assert stale["review_gate"]["state"] == "quotes" and not stale["orders"]
    fresh_at = late + timedelta(seconds=1)
    same = PortfolioWorker(store).tick(name, session, snap, example_quotes(history, fresh_at), fresh_at, swing=view)
    assert same["orders"] and same["review_gate"]["state"] == "complete"
    assert {order["expires"] for order in same["orders"].values()} == {utcstamp(fresh_at + timedelta(minutes=30))}
    worker.tick(name, session, snap, example_quotes(history, fresh_at), fresh_at, swing=view)
    reviews = store.events(name, "review")
    assert len(reviews) == 1 and reviews[0]["timing"] == "recovery"


def test_paper_swing_records_missed_review_at_recovery_cutoff(rig, inputs):
    store, worker, _, _ = rig
    session, snap, history, prices = market_fixture(inputs)
    assert store.commit("swing", 0, {**new_book(100_000_000, "monthly"), "strategy": SWING}, [])
    at = session.closes - timedelta(minutes=30)
    state = worker.tick("swing", session, snap, example_quotes(history, at), at,
                        swing=evaluate(snap, prices, {}, at, SWING))
    assert state["review_gate"]["state"] == "missed"
    assert not state["orders"] and not store.events("swing", "review")


def test_verified_positive_event_changes_the_submitted_buy(rig, inputs):
    store, worker, _, now = rig
    session, snap, history, prices = market_fixture(inputs)
    for row in prices["rows"].values():
        row["close"] = row["sma50"] + 1
    technical = evaluate(snap, prices, {}, now, TECHNICAL)
    key = technical["snapshot"].rows[20].member.key
    prior = session.closes - (session.day - session.prior)
    prices["rows"][key]["confirmations"][str(session.prior)] = [True, 2.0]
    data = {
        "events": [event(key, "guidance_raise", prior - timedelta(hours=2))],
        "session_closes": {str(session.prior): prior.isoformat()},
    }
    swing = evaluate(snap, prices, data, now, SWING)
    assert store.commit("swing", 0, {**new_book(100_000_000, "monthly"), "strategy": SWING}, [])
    state = worker.tick("swing", session, snap, example_quotes(history, now), now,
                        swing={**swing, "comparison": technical})
    assert state["orders"][key]["side"] == "BUY"
    review = store.events("swing", "review")[0]
    assert key in review["decision"]["policy_changes"]
    assert not store.events("paper", "order")


def test_critical_event_partial_fill_survives_restart_and_deduplicates(rig, inputs):
    store, _, _, now = rig
    session, snap, history, prices = market_fixture(inputs)
    key = snap.rows[0].member.key
    row = snap.rows[0].member
    started = now + timedelta(hours=1)
    initial = new_book(100_000_000, "monthly")
    mark = int(history[key][-1].close * 100)
    initial["cash"] -= 80 * mark
    initial["positions"][key] = {
        "symbol": row.symbol, "sector": row.sector, "qty": 80, "tick": 5,
        "cost": 80 * mark, "mark": mark, "opened_session": str(session.prior),
    }
    initial.update(strategy=SWING, formed=True, last_session=str(session.day), review=str(session.day))
    assert store.commit("swing", 0, initial, [])
    verified = event(key, "payment_default", started - timedelta(seconds=1))
    duplicate = event(key, "payment_default", started, identifier="same-incident-followup")
    worker = PortfolioWorker(store)
    for index, size in enumerate((120, 120, 120, 120)):
        at = started + timedelta(seconds=index + 1)
        view = evaluate(snap, prices, {"events": [verified, duplicate]}, at, SWING)
        state = worker.tick("swing", session, snap, example_quotes(history, at, size),
                            at, swing=view)
        if index == 1:
            assert state["positions"][key]["qty"] == 50
            worker = PortfolioWorker(store)
    assert state["positions"][key]["qty"] == 40
    assert not state["orders"]
    assert len(store.events("swing", "disclosure_reduction")) == 1
    assert len(store.events("swing", "fill")) == 2
    assert not store.read("paper")[1]
    assert mode_state(store)[1]["mode"] == "paper"


def test_model_quote_must_be_in_source_and_establish_event(rig, inputs):
    _, _, _, now = rig
    member = {"key": "X|abc", "symbol": "XYZ", "name": "XYZ Industries", "sector": "Chemicals"}
    order = event(member["key"], "binding_award", now)
    quote = "XYZ Industries received a binding purchase order of INR 40 crore."
    answer = {"kind": "binding_award", "scope": "XYZ", "amount_inr": 400_000_000,
              "evidence": quote}
    assert validate_event(answer, quote, order, member, {"XYZ": member}, now)
    assert validate_event({**answer, "amount_inr": 900_000_000}, quote, order,
                          member, {"XYZ": member}, now) is None
    assert validate_event(answer, "We are considering a tender.", order, member,
                          {"XYZ": member}, now) is None
    direct = "The company has received a binding purchase order of INR 40 crore."
    result = explicit_event(direct, order, member, {"XYZ": member}, now)
    assert result["kind"] == "binding_award" and result["amount_inr"] == 400_000_000
    assert explicit_event("We may receive a binding order.", order, member,
                          {"XYZ": member}, now) is None


def seed_forward_results(store, start, count):
    for i in range(count):
        day = start + timedelta(days=i)
        prior = day - timedelta(days=1)
        at = datetime.combine(day, datetime.min.time(), IST) + timedelta(hours=17)
        store.put(f"nifty500-tri/{prior}", {"value": 100 + i / 20})
        store.put(f"nifty500-tri/{day}", {"value": 100 + (i + 1) / 20})
        for book, end in (("paper", 100_060), ("swing-technical", 100_080), ("swing", 100_170)):
            revision, state = store.read(book)
            state = state or new_book(100_000_000, "monthly")
            events = [Event.make(
                "close", at, day=str(day), prior=str(prior), forward_observed=True,
                equity=end, opening_equity=100_000, cost_stress_paise=20,
                session_fees_paise=10, turnover=500, invested=80_000,
            )]
            if book == "swing" and i % 2 == 0:
                events.append(Event.make("review", at, decision={
                    "session": str(day), "policy_changes": ["SYNTH|001"],
                }))
            assert store.commit(book, revision, state, events)
            store.put(f"session-audit/{book}/{day}", {"cash_reconciled": True})


def test_forward_promotion_and_rollback_use_journal_without_replacing_main_book(rig, inputs):
    store, worker, _, now = rig
    session, snap, history, prices = market_fixture(inputs)
    strategies = Strategies(store)
    assert store.commit("paper", 0, new_book(100_000_000, "monthly"), [])
    start = session.day - timedelta(days=61)
    trial = {"version": SWING, "changes": [], "start": str(start),
             "status": "collecting", "track": "fixture"}
    strategies.update(lambda state: state.update(trial=trial) or [])
    seed_forward_results(store, start, 60)
    score = comparison(store, trial)
    assert score["qualifies"]
    assert score["changed"] == 30
    assessed_at = now - timedelta(days=1)
    legacy = strategies.transition(assessed_at, "promotion", SWING, [], "Legacy automatic transition")
    strategies.update(lambda state: state.update(transition=legacy) or [])
    assert strategies.prepare_transition(session, now) is None
    strategies.assess(assessed_at)
    candidate = strategies.read()["promotion_review"]
    assert strategies.prepare_transition(session, now) is None
    assert not store.read("previous-paper")[1]
    with pytest.raises(ValueError, match="latest strategy evidence"):
        strategies.approve_promotion("0" * 20, "Verified evidence", assessed_at)
    with pytest.raises(ValueError, match="reason"):
        strategies.approve_promotion(candidate["id"], "  ", assessed_at)
    approved = strategies.approve_promotion(candidate["id"], "Verified evidence", assessed_at)
    assert strategies.approve_promotion(candidate["id"], "Verified evidence", assessed_at) == approved
    assert len(store.events("paper-strategy", "promotion_approved")) == 1
    assert approved["approval"]["score"] == score
    plan = strategies.prepare_transition(session, now)
    assert plan["action"] == "promotion"
    before = deepcopy(store.read("paper")[1])
    view = evaluate(snap, prices, {}, now, SWING)
    # Missing quotes keep the choice pending.
    attempted = worker.tick("paper", session, snap, {}, now, strategy=SWING, swing=view, transition=plan)
    assert attempted == before
    main = worker.tick("paper", session, snap, example_quotes(history, now), now,
                       strategy=SWING, swing=view, transition=plan)
    assert main["cash"] == before["cash"] and main["strategy"] == SWING
    assert len(store.events("paper", "strategy_transition")) == 1
    strategies.finish(now)
    assert strategies.read()["active"] == SWING
    assert strategies.read()["previous"]["version"] == MONTHLY
    assert len(store.events("paper", "close", 100)) == 60
    store.put(f"session-audit/paper/{session.day}", {"cash_reconciled": False})
    at = now + timedelta(hours=8)
    revision, state = store.read("paper")
    assert store.commit("paper", revision, state, [Event.make(
        "close", at, day=str(session.day), opening_equity=100_000, equity=97_000,
        forward_observed=True,
    )])
    strategies.assess(at)
    assert strategies.read()["transition"]["action"] == "rollback"
    assert strategies.read()["transition"]["version"] == MONTHLY
    assert mode_state(store)[1]["mode"] == "paper"


def test_financial_parser_checks_quarter_currency_and_issuer(rig):
    _, _, _, now = rig
    content = b"""
      <xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:n="urn:nse">
        <context id="q"><period><startDate>2026-07-01</startDate><endDate>2026-09-30</endDate></period></context>
        <n:ISIN contextRef="q">INE123456782</n:ISIN>
        <n:NatureOfReportStandaloneConsolidated contextRef="q">Consolidated</n:NatureOfReportStandaloneConsolidated>
        <n:RevenueFromOperations contextRef="q" unitRef="INR">300000</n:RevenueFromOperations>
        <n:ProfitLossForPeriod contextRef="q" unitRef="INR">40000</n:ProfitLossForPeriod>
      </xbrl>"""
    meta = {"qe_Date": "30-SEP-2026", "seq_Id": "five", "consolidated": "Consolidated", "xbrl": "official"}
    assert quarterly_facts(content, {"isin": "INE123456782", "key": "ABC"}, meta, now, now)["profit"] == 40000
    with pytest.raises(ValueError):
        quarterly_facts(content, {"isin": "wrong", "key": "ABC"}, meta, now, now)


@pytest.mark.asyncio
async def test_official_total_return_parser_never_substitutes_price_index(rig):
    store, _, _, _ = rig
    def response(request):
        return httpx.Response(200, json=[{
            "Index Name": "Nifty 500", "Date": f"0{day} Dec 2026", "TotalReturnsIndex": value,
        } for day, value in ((3, "38722.88"), (4, "38750.28"))])
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as http:
        await refresh_tri(http, store, date(2026, 12, 4), date(2026, 12, 3))
    assert store.get("nifty500-tri/2026-12-04")["value"] == 38750.28


@pytest.mark.asyncio
async def test_paper_worker_enrolls_shadows_and_serves_evidence_and_weekly_review(rig, inputs):
    store, _, _, now = rig
    original, snap, history, prices = market_fixture(inputs)
    session = original.model_copy(update={"week_last": True})
    calls = []

    def models(req):
        if req.url.host == "www.niftyindices.com":
            return httpx.Response(200, json=[])
        calls.append(json.loads(req.content)["messages"][0]["content"])
        body = {"review": "Check later entries.", "proposal": "guidance-pause-3"}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(body)}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(models)) as venues:
        app = create_app(Settings(token="operator", freemodel="f", groq="g", scheduler=False, single_paper=False),
                         store=store, http=venues)
        # Keep the fixture responsible for closing the store after lifespan.
        runtime = None
        try:
            async with app.router.lifespan_context(app):
                runtime = app.state.runtime
                runtime.session, runtime.snapshot = session, snap.model_copy(update={"source": "Upstox"})
                runtime.swing_prices = prices
                runtime.leased_until = time.monotonic() + 120
                runtime.strategies.enroll(session, now - timedelta(minutes=20))
                runtime.merge(example_quotes(history, now))
                await runtime.process(now)
                filled = now + timedelta(seconds=2)
                runtime.merge(example_quotes(history, filled))
                await runtime.process(filled)
                await runtime.process(session.closes + timedelta(hours=1))
                store.put(f"nse-hours/{session.prior}", {"hours": [
                    (session.opens - timedelta(days=1)).isoformat(),
                    (session.closes - timedelta(days=1)).isoformat(),
                ]})
                await runtime.report(session)
                await runtime.report(session)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url="http://test") as client:
                    headers = {"Authorization": "Bearer operator"}
                    assert (await client.get("/api/dashboard?book=swing")).status_code == 401
                    payload = (await client.get("/api/dashboard?book=swing", headers=headers)).json()
                    assert {"paper", "swing", "swing-technical"} <= set(payload["books"])
                    assert payload["mode"] == "paper" and payload["strategy"]["active"] == MONTHLY
                    review = (await client.get("/api/decisions?book=swing", headers=headers)).json()["review"]
                    assert review["decision"]["strategy"] == SWING
                    assert any(row.get("fills") for row in review["decision"]["rows"])
                assert len(calls) == 2
                weekly = json.loads(calls[-1].split("\n")[-1])
                assert weekly["sessions"][0]["session"] == str(session.prior)
                assert weekly["sessions"][0]["monthly_paper"] is None
                assert weekly["sessions"][-1]["daily_proposal"] == "guidance-pause-3"
                assert len(store.events("paper-strategy", "experiment_proposal")) == 1
                runtime.store = None
        finally:
            if runtime is not None:
                runtime.store = None
