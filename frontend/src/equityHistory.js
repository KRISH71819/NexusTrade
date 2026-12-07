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
  const samples = history
    .filter((row) => sessionDay(row.at) === day && Number.isFinite(row.equity))
    .map((row) => ({ time: seconds(row.at), amount: row.equity, kind: row.fresh ? "fresh" : "partial" }))
    .sort((left, right) => left.time - right.time);
  const latest = day && latestMark(state, samples);
  if (daily) {
    const recordedDays = new Set(history.map((row) => sessionDay(row.at)));
    const points = new Map();
    for (const close of closes) {
      // Preserve an empty session on the date axis if it has no market marks.
      points.set(close.day, close.observed || recordedDays.has(close.day)
        ? { time: close.day, amount: close.equity, kind: close.observed ? "close" : "incomplete" }
        : { time: close.day });
    }
    if (latest && points.get(day)?.kind !== "close" && points.get(day)?.kind !== "incomplete") {
      points.set(day, { ...latest, time: day, kind: latest.kind === "fresh" ? "pending" : "pending-partial" });
    }
    return [...points.values()].sort((left, right) => left.time.localeCompare(right.time));
  }

  const points = new Map();
  if (latest && session?.day === day && Number.isFinite(seconds(session.opens))) {
    const time = seconds(session.opens);
    points.set(time, { time, amount: state.prior_equity, kind: "opening" });
  }
  for (const point of samples) points.set(point.time, point);
  if (latest) points.set(latest.time, latest);
  const sealed = closes.find((row) => row.day === day);
  if (sealed?.observed && (latest || session?.day === day)) {
    const time = latest?.time ?? seconds(session.closes);
    if (Number.isFinite(time)) points.set(time, { time, amount: sealed.equity, kind: "close" });
  }
  return [...points.values()].sort((left, right) => left.time - right.time);
}
