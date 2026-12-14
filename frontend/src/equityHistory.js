const indianDate = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});

export function sessionDay(at) {
  const stamp = Date.parse(at);
  if (!Number.isFinite(stamp)) return null;
  const parts = Object.fromEntries(
    indianDate.formatToParts(stamp).map(({ type, value }) => [type, value]),
  );
  return [parts.year, parts.month, parts.day].join("-");
}

function seconds(at) {
  return Math.floor(Date.parse(at) / 1000);
}

function latestMark(state, samples) {
  const mark = state.equity_mark;
  if (mark?.day === state.last_session && Number.isFinite(seconds(mark.at))) {
    return { time: seconds(mark.at), amount: state.equity, kind: mark.fresh ? "fresh" : "partial" };
  }
  // Earlier books only stored the last quote per holding. Use those times
  // to place the latest saved equity without using the post-session worker's clock.
  const quotes = Object.keys(state.positions).map((key) => state.quote_times[key]);
  const current = quotes.filter((at) => sessionDay(at) === state.last_session).map(seconds);
  const lastQuote = Math.max(...current);
  const sample = samples.at(-1);
  if (!Number.isFinite(lastQuote)) return sample;
  if (sample?.amount === state.equity && sample.time >= lastQuote) return sample;
  return {
    time: Math.max(lastQuote, sample?.time ?? lastQuote),
    amount: state.equity,
    kind: "partial",
  };
}

export function equityHistory({ state, history, closes, equity_session: session }, daily) {
  const day = state.last_session;
  const started = Date.parse(state.paper_started_at);
  const samples = history
    .filter((row) => sessionDay(row.at) === day && Number.isFinite(row.equity)
      && (!Number.isFinite(started) || Date.parse(row.at) >= started))
    .map((row) => ({ time: seconds(row.at), amount: row.equity, kind: row.fresh ? "fresh" : "partial" }))
    .sort((left, right) => left.time - right.time);
  const latest = day && latestMark(state, samples);
  if (daily) {
    const recordedDays = new Set(history.map((row) => sessionDay(row.at)));
    const points = new Map();
    for (const close of closes) {
      // Preserve an empty session on the date axis if it has no market marks.
      points.set(close.day, close.observed || recordedDays.has(close.day)
        ? { time: close.day, amount: close.equity, kind: close.finalized === false ? "pending" : close.observed ? "close" : "incomplete" }
        : { time: close.day });
    }
    if (latest && points.get(day)?.kind !== "close" && points.get(day)?.kind !== "incomplete") {
      points.set(day, { ...latest, time: day, kind: latest.kind === "fresh" ? "pending" : "pending-partial" });
    }
    return [...points.values()].sort((left, right) => left.time.localeCompare(right.time));
  }

  const points = new Map();
  if (latest && session?.day === day && Number.isFinite(seconds(session.opens))) {
    const time = sessionDay(state.paper_started_at) === day
      ? Math.max(seconds(session.opens), seconds(state.paper_started_at)) : seconds(session.opens);
    points.set(time, { time, amount: closes.find(c => c.day === day)?.opening_equity ?? state.prior_equity, kind: "opening" });
  }
  for (const point of samples) points.set(point.time, point);
  if (latest) points.set(latest.time, latest);
  const sealed = closes.find((row) => row.day === day);
  if (sealed?.observed && sealed.finalized !== false && (latest || session?.day === day)) {
    const time = latest?.time ?? seconds(session.closes);
    if (Number.isFinite(time)) points.set(time, { time, amount: sealed.equity, kind: "close" });
  }
  return [...points.values()].sort((left, right) => left.time - right.time);
}

function weekBeginning(day) {
  const date = new Date(day + "T00:00:00Z");
  date.setUTCDate(date.getUTCDate() - (date.getUTCDay() + 6) % 7);
  return date.toISOString().slice(0, 10);
}

function profitLoss(start, mark, opening) {
  const amount = mark && Number.isFinite(opening) ? mark.amount - opening : null;
  return {
    start,
    end: mark?.time,
    kind: mark?.kind,
    amount,
    percent: amount != null && opening > 0 ? (amount / opening) * 100 : null,
  };
}

export function periodPnl(data) {
  const { state, closes } = data;
  const day = state.last_session;
  if (!day) {
    return { daily: profitLoss(), weekly: profitLoss() };
  }

  const monday = weekBeginning(day);
  const firstDay = sessionDay(state.paper_started_at) || state.strategy_seed_day;
  const start = firstDay > monday ? firstDay : monday;
  const marks = equityHistory(data, true).filter(({ amount }) => Number.isFinite(amount));
  const sessionMark = marks.find((mark) => mark.time === day);
  const sessionClose = closes.find((close) => close.day === day);
  const weekMark = marks.findLast((mark) => mark.time >= start && mark.time <= day);
  const firstClose = closes.find((close) => close.day >= start && close.day <= day);
  const weekOpening = firstDay === start
    ? state.initial
    : firstClose ? firstClose.opening_equity : state.prior_equity;

  return {
    daily: profitLoss(day, sessionMark, sessionClose?.finalized === true ?
      sessionClose.opening_equity : sessionClose?.opening_equity ?? state.prior_equity),
    weekly: profitLoss(start, weekMark, weekOpening),
  };
}
