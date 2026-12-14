import assert from "node:assert/strict";
import { test } from "node:test";
import { equityHistory, periodPnl, sessionDay } from "../src/equityHistory.js";

const day = "2026-12-07";
const session = { day, opens: day + "T09:15:00+05:30", closes: day + "T15:30:00+05:30" };
const data = {
  equity_session: session,
  state: {
    last_session: day,
    prior_equity: 99756181,
    equity: 100731871,
    positions: { a: {}, b: {} },
    quote_times: { a: day + "T15:31:21+05:30", b: day + "T14:58:01+05:30" },
  },
  history: [
    { at: "2026-12-04T10:00:00Z", equity: 99756181, fresh: true },
    { at: day + "T03:46:00Z", equity: 99700000, fresh: true },
    { at: day + "T10:00:00Z", equity: 100741796, fresh: false },
  ],
  closes: [
    { day: "2026-12-03", equity: 100000000, observed: false },
    { day: "2026-12-04", equity: 99756181, observed: true },
  ],
};

test("maps journal timestamps to an ISO market day in India", () => {
  assert.equal(sessionDay("2026-12-06T21:00:00Z"), day);
  assert.equal(sessionDay("bad value"), null);
});

test("fresh paper begins at the reset time with no pre-reset points or inherited returns", () => {
  const at = day + "T11:37:02.992+05:30";
  const fresh = {
    ...data, closes: [],
    state: { ...data.state, paper_started_at: at, initial: 100000000, prior_equity: 100000000 },
  };
  const points = equityHistory(fresh, false);
  assert.equal(points[0].time, Math.floor(Date.parse(at) / 1000));
  assert.equal(points[0].amount, 100000000);
  assert.ok(points.every(({ time }) => time >= points[0].time));
  assert.equal(periodPnl(fresh).weekly.amount, fresh.state.equity - fresh.state.initial);
});

test("session keeps opening equity, partial marks and the saved portfolio value", () => {
  const points = equityHistory(data, false);
  assert.deepEqual(points.map(({ kind, amount }) => [kind, amount]), [
    ["opening", 99756181], ["fresh", 99700000], ["partial", 100741796],
    ["partial", 100731871],
  ]);
  assert.equal(points.at(-1).time, Date.parse(data.state.quote_times.a) / 1000);
});

test("daily uses market dates, identifies pending marks and prefers the sealed close", () => {
  assert.deepEqual(equityHistory(data, true), [
    { time: "2026-12-03" },
    { time: "2026-12-04", amount: 99756181, kind: "close" },
    { time: day, amount: 100731871, kind: "pending-partial" },
  ]);
  const settled = {
    ...data,
    closes: [...data.closes, { day, at: day + "T11:00:00Z", equity: 100731871, observed: true }],
  };
  assert.deepEqual(equityHistory(settled, true).at(-1), {
    time: day, amount: 100731871, kind: "close",
  });
  assert.equal(equityHistory(settled, false).at(-1).time, Date.parse(data.state.quote_times.a) / 1000);
});

test("does not show a stale valuation from the preceding day as today's point", () => {
  const empty = {
    ...data, history: [], state: { ...data.state, quote_times: {},
      equity_mark: { at: "2026-12-04T10:00:00Z", day: "2026-12-04", fresh: true } },
  };
  assert.deepEqual(equityHistory(empty, false), []);
  assert.equal(equityHistory(empty, true).at(-1).time, "2026-12-04");
});

test("Monday's weekly P&L starts from Monday's opening equity", () => {
  const { daily, weekly } = periodPnl(data);
  assert.deepEqual(weekly, daily);
  assert.equal(daily.amount, 975690);
  assert.equal(daily.kind, "pending-partial");
});

const tuesday = "2026-12-08";
const nextSession = {
  ...data,
  state: {
    ...data.state, last_session: tuesday, equity: 100500000, prior_equity: 100731871,
    equity_mark: { day: tuesday, at: tuesday + "T12:00:00+05:30", fresh: true },
  },
  closes: [...data.closes, { day, equity: 100731871, opening_equity: 99756181, observed: true }],
};

test("weekly P&L includes the current session without double-counting earlier days", () => {
  const { daily, weekly } = periodPnl(nextSession);
  assert.equal(daily.amount, -231871);
  assert.equal(weekly.amount, 743819);
  assert.equal(weekly.start, day);
  assert.equal(weekly.end, tuesday);
});

test("a shadow book starts its weekly P&L from its own midweek seed", () => {
  const shadow = {
    ...nextSession, closes: [],
    state: { ...nextSession.state, initial: 100731871, strategy_seed_day: tuesday },
  };
  const { daily, weekly } = periodPnl(shadow);
  assert.deepEqual(weekly, daily);
  assert.equal(weekly.amount, -231871);
});

test("pre-open keeps this week's previous close while the daily total is pending", () => {
  const preopen = {
    ...nextSession,
    state: {
      ...nextSession.state, equity: 100731871,
      equity_mark: { day, at: day + "T15:30:00+05:30", fresh: true },
    },
  };
  const { daily, weekly } = periodPnl(preopen);
  assert.equal(daily.amount, null);
  assert.equal(weekly.amount, 975690);
  assert.equal(weekly.end, day);
  assert.equal(weekly.kind, "close");
});

test("official closes correct daily and weekly P&L without mutating a live quote", () => {
  const close = { day, opening_equity: 99700000, equity: 100688966, finalized: true, observed: true };
  const input = { ...data, closes: [...data.closes, close] };
  assert.equal(equityHistory(input, true).at(-1).amount, close.equity);
  assert.equal(periodPnl(input).daily.amount, close.equity - close.opening_equity);
  assert.equal(periodPnl(input).weekly.amount, close.equity - close.opening_equity);
  assert.equal(input.state.equity, 100731871);
  assert.equal(equityHistory(input, false)[0].amount, close.opening_equity);
});

test("unreconciled prior close cannot be presented as a finalized return", () => {
  const close = { day, equity: 100688966, opening_equity: null, observed: true, finalized: true };
  const input = { ...data, closes: [...data.closes, close] };
  assert.equal(periodPnl(input).daily.amount, null);
  assert.equal(periodPnl(input).weekly.percent, null);
  close.finalized = false;
  assert.equal(equityHistory(input, true).at(-1).kind, "pending-partial");
});
