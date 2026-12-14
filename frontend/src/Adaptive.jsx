import { useEffect, useState } from "react";
import { Activity, ShieldCheck, Clock3, Database } from "lucide-react";
import { request } from "./api";
import { dateTime, pct, rupees } from "./format";
import { marketHref } from "./Market";

const percent = n => n == null ? "—" : pct(n * 100);
const count = n => new Intl.NumberFormat("en-IN").format(n || 0);
const amount = n => <span className={n == null ? "" : n < 0 ? "loss" : "gain"}>{rupees(n)}</span>;
const sessionDate = new Intl.DateTimeFormat("en-IN", {
  weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: "Asia/Kolkata",
});
const paperStatus = {
  scheduled: "Scheduled", active: "Paper trading active", waiting: "Waiting for data",
  paused: "Paper entries paused", review: "Review required",
};

export function PaperStatus({ data }) {
  const start = data.signal_trial?.paper_start;
  if (!start) return <p>{data.state.reason}</p>;
  const day = sessionDate.format(new Date(start.started || start.start_day));
  const liveReason = data.state.status === "incomplete_data" ? data.state.reason : null;
  if (start.status === "review") return <p>New paper entries need a strategy review. See Research.</p>;
  if (start.status === "paused") return <p>Paper entries paused. Check the portfolio controls and risk limits.</p>;
  if (!start.started) return <p>
    <b>Automatic paper trading scheduled from {day}.</b> The strategy checks existing risk at the open.
    On a regular day, buy scans start at 9:35 am IST and repeat every five minutes.
    Historical verification runs separately.
    {liveReason && <> {liveReason}</>}
  </p>;
  return <p>
    {data.state.paper_started_at
      ? <b>Started fresh with {rupees(data.state.initial)} cash on {dateTime(data.state.paper_started_at)} IST. </b>
      : <b>Intraday paper trading since {day}. </b>}
    {liveReason || data.state.breakout_status || "Waiting for the next scan."}
  </p>;
}

const label = key => ({
  candidate: "Adaptive", breakout: "Breakout", pullback: "Pullback", inherited: "Inherited",
  breakout_v1: "Original breakout", monthly: "Monthly momentum", weekly: "Weekly momentum",
  swing: "Swing", technical: "Technical swing", vwap: "VWAP crossover", orb: "Opening range",
  intraday: "Same day only", rules: "Rules only", positive_net: "Profitable after costs",
  primary_returns: "Beat both primary references", drawdown: "Drawdown under 5% and within references",
  double_costs: "Profitable at double costs", down_market: "Stronger in falling markets",
  benchmark: "Beat Nifty 500 TRI", confidence: "Positive 95% lower bound", execution: "Verified exits and fills",
  matched_sessions: "Matched trading sessions", both_halves: "Better in both halves",
  comparisons: "Complete comparisons", changed_decisions: "Different decisions on 20 days",
}[key] || key.replaceAll("_", " "));

function Facts({ items }) {
  return <dl className="risk-facts">{items.map(([term, value]) =>
    <div key={term}><dt>{term}</dt><dd>{value}</dd></div>)}</dl>;
}

export function Protection({ data }) {
  const r = data.protection;
  if (!r) return null;
  const m = data.state.market;
  const preview = data.state.strategy !== "nse-adaptive-v2";
  const scheduled = preview && data.signal_trial?.paper_start?.status === "scheduled";
  const sum = (r.reductions || []).reduce((total, row) => total + row.value, 0);
  const weight = r.gross / Math.max(r.equity || data.state.equity, 1);
  const maxWeight = m?.valid ? r.gross_limit / Math.max(r.equity || data.state.equity, 1) : null;
  return <section className="risk-section">
    <div className="section-bar">
      <h2><ShieldCheck size={18} /> Portfolio protection</h2>
      <span className="mode-tag">{scheduled ? "Opening estimate" : preview ? "Preview only" : "Paper trial"} · {r.risk_scale === 0.5 ? "Half risk" : "Normal limits"}</span>
    </div>
    <div className="risk-pair">
      <div>
        <p>Planned loss to stops · {r.basis === "NSE official" ? "Official close " + r.day : "Latest marks"}</p>
        <div className="risk-meter-label">
          <strong className={r.planned_loss > r.total_limit ? "loss" : ""}>{rupees(r.planned_loss)}</strong>
          <span>of {rupees(r.total_limit)} allowed</span>
        </div>
        <div className="risk-track"><i className={r.planned_loss > r.total_limit ? "over" : ""}
          style={{width: Math.min(100, 100 * r.planned_loss / Math.max(1, r.total_limit)) + "%"}} /></div>
        <small>Includes estimated costs and outstanding purchases. Gaps and missing buyers can increase losses.</small>
      </div>
      <div>
        <p><Activity size={16} /> {m?.valid ? "Nifty 500 · " + m.condition : "Waiting for the next market scan"}</p>
        <div className="risk-meter-label">
          <strong>{percent(weight)} invested</strong><span>{maxWeight == null ? "New risk paused" : percent(maxWeight) + " permitted"}</span>
        </div>
        <div className="risk-track"><i style={{width: Math.min(weight * 100, 100) + "%"}} /></div>
        <small>{m?.valid ? dateTime(m.cutoff) + " IST · Breadth " + percent(m.breadth) +
          " · Relative volatility " + m.volatility_ratio.toFixed(2) + "×" : "Exposure limits update every five minutes during trading."}</small>
      </div>
    </div>
    <Facts items={[
      ["Peak profit", rupees(r.peak_profit)], ["Best closing profit", rupees(r.closing_profit)],
      ["Current profit", amount(r.profit)], ["Intervention level", rupees(r.floor)],
      ["Risk left for entries", rupees(r.available)], ["Daily loss room", rupees(r.day_remaining)],
      ["Per trade", rupees(r.trade_limit)], ["Per correlated group", rupees(r.group_limit)],
    ]} />
    {!r.profit_floor && <p>The profit lock starts at a verified 3% closing gain. The current intervention level can still allow a loss of starting capital.</p>}
    {r.violations?.length > 0 && <p className="budget-note">
      <b>{scheduled ? "At the open, paper sales will try to bring holdings within limits before new buys." :
        "Additional purchases blocked."}</b> {r.violations.join(" · ")}
    </p>}
    {r.reductions?.length > 0 && <details>
      <summary>Proposed reductions · {r.reductions.length} {r.reductions.length === 1 ? "holding" : "holdings"} · {rupees(sum)}</summary>
      <p>Indicative quantities after cancelling pending buys. {preview && !scheduled
        ? "No reduction orders from this preview."
        : "Paper reductions use fresh bids and available depth during market hours."}</p>
      {r.entry_reserve > 0 && (!preview || scheduled) && <p>The initial reduction aims to free {rupees(r.entry_reserve)} of planned risk
        for a qualifying trade within the combined limit.</p>}
      {!r.correlations_complete && <p>Some histories are missing. The preview groups unknown correlations conservatively.</p>}
      <div className="table-scroll"><table><thead><tr>
        <th>Stock</th><th>Held</th><th>Reduce by</th><th>Keep</th><th>Estimated value</th><th>Stop risk now</th>
      </tr></thead><tbody>{r.reductions.map(row =>
        <tr key={row.key}><td><a href={marketHref(row.key)}>{row.symbol}</a></td><td>{row.held}</td>
          <td>{row.qty}</td><td>{row.held-row.qty}</td><td>{rupees(row.value)}</td><td>{rupees(r.risks[row.key])}</td></tr>
      )}</tbody></table></div>
    </details>}
    <details>
      <summary>Profit by strategy · {r.basis || "Latest marks"}</summary>
      <div className="table-scroll"><table><thead><tr><th>Origin</th><th>Stocks</th><th>Realized and distributions</th><th>Open P&L</th><th>Total</th></tr></thead>
        <tbody>{Object.entries(data.attribution).map(([name, item]) => <tr key={name}>
          <td>{label(name)}</td><td>{item.positions}</td><td>{amount(item.realized)}</td><td>{amount(item.open)}</td><td>{amount(item.total)}</td>
        </tr>)}</tbody></table></div>
      {data.state.paper_started_at
        ? <p>Earlier holdings and results are in <a href="#research">Research → Previous paper strategy</a>.</p>
        : <p>Results before the first adaptive trade stay with the inherited portfolio.</p>}
    </details>
  </section>;
}

export function SignalLog({ data, token }) {
  const [stack, setStack] = useState([""]);
  const [page, setPage] = useState(null);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const cursor = stack.at(-1);
  const refreshKey = [data.signals?.[0]?.at, data.fills?.[0]?.id, data.order_events?.[0]?.at].join("/");
  useEffect(() => {
    const abort = new AbortController();
    setPage(prior => prior?.sourceCursor === cursor ? prior : null);
    setError("");
    request("/api/research/signals?limit=25" + (cursor ? "&before=" + cursor : ""), token, {signal: abort.signal})
      .then(result => { if (!abort.signal.aborted) setPage({...result, sourceCursor: cursor}); })
      .catch(e => { if (!abort.signal.aborted) setError(e.message); });
    return () => abort.abort();
  }, [token, cursor, retry, refreshKey]);
  return <section>
    <div className="section-bar">
      <h2>Intraday signals</h2>
      <div className="controls">
        <button disabled={stack.length < 2} onClick={() => setStack(stack.slice(0, -1))}>Newer</button>
        <span>Page {stack.length}</span>
        <button disabled={!page?.next} onClick={() => setStack([...stack, page.next])}>Older</button>
      </div>
    </div>
    {data.latest_scan && <p>{dateTime(data.latest_scan.cutoff)} IST · {data.latest_scan.covered} of {data.latest_scan.eligible} stocks covered · {data.latest_scan.status}</p>}
    {error && <p role="alert">{error} <button onClick={() => setRetry(retry + 1)}>Retry</button></p>}
    {!page && !error && <p role="status">Loading signals…</p>}
    {page && !page.items.length && <p>No signals recorded.</p>}
    {!!page?.items.length && <div className="table-scroll"><table className="signal-log">
      <thead><tr><th>Stock / IST</th><th>Setup</th><th>Decision</th><th>Gross</th><th>Costs</th><th>Net</th><th>Risk</th>
        <th>Qty</th><th>Entry limit</th><th>Stop</th><th>Target</th><th>Expiry (IST)</th></tr></thead>
      <tbody>{page.items.map(s => <tr key={s.cursor}>
        <td><a href={marketHref(s.key)}>{s.symbol}</a><small>{dateTime(s.signal_at)}</small></td>
        <td>{label(s.setup || "breakout")}<small>{s.relative_volume}× volume</small></td>
        <td className="decision-text"><b>{s.status}</b> · {s.reason || s.rationale || "Opening range"}
          {s.order_id && <small>{s.filled_qty ?? 0} filled {s.cancelled ? " · " + s.cancelled : ""}</small>}
          {s.reliability && <small>{s.reliability.positive} of {s.reliability.count} prior examples profitable</small>}</td>
        <td>{percent(s.expected_gross)}<small>{s.forecast}</small></td><td>{rupees(s.cost_paise)}</td>
        <td>{percent(s.expected_net)}<small>{rupees(s.expected_net_paise)}</small></td><td>{rupees(s.risk_paise)}</td>
        <td>{s.quantity ?? (s.estimate_qty ? s.estimate_qty + " est." : "—")}</td><td>{rupees(s.entry)}</td>
        <td>{rupees(s.stop)}</td><td>{s.target != null ? rupees(s.target) : s.setup ? "Trail" : "—"}</td><td>{dateTime(s.expires)}</td>
      </tr>)}</tbody>
    </table></div>}
    <p>Gross and net values are estimates. Older signals may lack cost estimates. A submitted order can remain unfilled.</p>
  </section>;
}

function Evaluation({ score }) {
  if (!score?.metrics || !score.start || !score.end) return null;
  return <>
    <p>{score.start} to {score.end} · Nifty 500 TRI {pct(score.tri_pct)} · Exposure-matched fund {pct(score.fund?.return_pct)}</p>
    <div className="table-scroll"><table>
      <thead><tr><th>Strategy</th><th>Net return</th><th>Double costs</th><th>Drawdown</th><th>Declining days</th><th>Orders</th><th>Fills</th><th>Fees</th><th>Exposure</th></tr></thead>
      <tbody>{Object.entries(score.metrics).map(([name, row]) => <tr key={name}>
        <td>{label(name)}</td><td>{pct(row.return_pct)}</td><td>{pct(row.double_cost_pct)}</td>
        <td>{pct(row.max_drawdown_pct)}</td><td>{pct(row.declining_pct)}</td><td>{row.orders}</td>
        <td>{row.fills}</td><td>{rupees(row.session_fees_paise)}</td><td>{pct(row.mean_exposure_pct)}</td>
      </tr>)}</tbody>
    </table></div>
    <p>95% interval for daily excess over the original breakout · {score.confidence?.interval_95?.map(percent).join(" to ") || "Insufficient evidence"} · Possible missed recovery days {score.possible_missed_recoveries ?? "—"}</p>
    <ul className="strategy-checks">{Object.entries(score.checks || {}).map(([k, v]) =>
      <li key={k}>{label(k)} <b>{v ? "Passed" : score.complete ? "Failed" : "Pending"}</b></li>)}</ul>
  </>;
}

export function ResearchTrial({ data, act, busy }) {
  const [reason, setReason] = useState("");
  const [size, setSize] = useState("1000000");
  if (data.book !== "paper") return null;
  const {historical: h, forward, approval, can_approve, coverage, build, paper_start: start} = data.signal_trial || {};
  const study = coverage?.candles;
  const inventory = study?.inventory || [];
  const recorder = data.health.recorder;
  const closes = data.closes.filter(c => c.finalized);
  const first = closes.find(c => c.tri && c.fund);
  const latest = closes.at(-1);
  const daily = closes.at(-2);
  return <>
    <section className="risk-section">
      <div className="section-bar"><h2><Clock3 size={18} /> Main Paper</h2>
        <span className="mode-tag">{start ? paperStatus[start.status] :
          data.state.entries_authorized ? "Automatic paper entries" : "Monitoring only"}</span></div>
      {start && <PaperStatus data={data} />}
      <p>One portfolio · Five-minute decisions · Protective exits between scans · {data.state.trial_parameters?.sessions > 1 ?
        "Up to " + data.state.trial_parameters.sessions + " sessions" : "Intraday entries only"}</p>
      <h3>Background verification</h3>
      {start && <p>Paper trading uses the intraday breakout and pullback rules while research collects evidence.
        Trades still require current data, room in the risk budget and a qualifying signal.</p>}
      <div className="trial-progress">{[
        ["Historical", h?.matched, 120, h?.status || "inconclusive"],
        [start ? "Paper comparison" : "Forward", forward?.matched, 60, forward?.status || (start ? "awaiting eligible closes" : "awaiting trial")],
        ["Changed decisions", forward?.changed, 20, "compared with original breakout"],
      ].map(([name,n,goal,status]) => <div key={name}><b>{name}</b><strong>{n || 0} / {goal}</strong>
        <progress value={n || 0} max={goal}/><small>{status}</small></div>)}</div>
      {h?.reason && !h?.additional_with_development && <p>{h.reason}</p>}
      {forward?.reason && <p>{forward.reason}</p>}
      {h?.additional_with_development > 0 && <p>
        The historical study needs {h.additional_with_development} more complete sessions.
        It uses 60 to compare rules, leaves 5 between samples, then tests on 120 unseen sessions.
        {start && " Main Paper has no minimum session count."}
      </p>}
      {h?.comparisons && <>
        <div className="controls">{["10000","1000000"].map(key =>
          <button key={key} className={size === key ? "chosen" : ""} onClick={() => setSize(key)}>{rupees(+key * 100)}</button>)}</div>
        <Evaluation score={h.comparisons[size]} />
      </>}
      {forward?.metrics && <h3>{start ? "Exploratory paper performance" : "Forward performance"}</h3>}
      <Evaluation score={forward}/>
      {build && <small>Strategy build {build.slice(0,12)} · {h?.id ? "Evidence " + h.id : "Independent evaluation pending"}</small>}
      {can_approve && h.id !== approval?.id && <form onSubmit={event => {
        event.preventDefault();
        act("/api/strategy/promotion/approve", {candidate_id: h.id, reason: reason.trim()});
      }}>
        <p>Approving this version starts a simulated trial on a later NSE session. It cannot activate Dhan.</p>
        <label>Approval reason <input required maxLength={500} value={reason} onChange={e => setReason(e.target.value)} /></label>
        <button disabled={busy || !reason.trim()}>Approve paper trial</button>
      </form>}
      {approval && !start && <p>{approval.id === h?.id && can_approve ?
        (data.state.breakout_approval === approval.id ? "Trial began " + data.state.breakout_started : "Approved for the next session") :
        "Earlier approval requires a current matching version."}</p>}
    </section>
    <section className="risk-section">
      <div className="section-bar"><h2><Database size={18}/> Private market evidence</h2><span>{recorder?.state || "Waiting"}</span></div>
      <Facts items={[
        ["Recorded days", count(coverage?.recorded)], ["Qualifying days", count(coverage?.qualified)],
        ["Quote updates this run", count(recorder?.counts?.quote)], ["Dropped rows", count(recorder?.dropped)],
        ...inventory.map(r => [r.minutes + "-minute candles", count(r.bars)]),
      ]}/>
      {recorder?.verified && <small>Private storage verified. Quote capture runs during market hours.</small>}
      {recorder?.last_saved && <p>Last saved {dateTime(recorder.last_saved)} IST</p>}
      {study && <>
        <h3>Exploratory signals · {study.dated_sessions[0]} to {study.dated_sessions.at(-1)}</h3>
        <p>Price movement from one minute after each signal to the end of minute 29, before fees. Overlapping examples are possible. These results cannot qualify a strategy for trading.</p>
        <div className="table-scroll"><table><thead><tr><th>Pattern</th><th>Examples</th><th>Average move</th><th>Median move</th><th>Positive</th></tr></thead>
          <tbody>{Object.entries(study.setups).map(([key, r]) => <tr key={key}>
            <td>{label(key)}</td><td>{r.observations}</td><td>{r.mean_move_bps} bps</td><td>{r.median_move_bps} bps</td><td>{pct(r.positive_pct)}</td></tr>)}</tbody>
        </table></div>
        <small>One basis point equals 0.01%. Price candles lack the bid, ask and quantity evidence needed to verify fills.</small>
      </>}
      {!!coverage?.recorded && <details><summary>Recorded coverage by day</summary>
        {Object.values(coverage.days || {}).sort((a,b) => b.day.localeCompare(a.day)).map(r =>
          <p key={r.day}>{r.day} · {r.qualified ? "Qualified" : r.issues?.join(", ")} · {count(r.quotes)} quotes</p>)}
      </details>}
    </section>
    {latest && first && daily && <section>
      <h2>Official closing performance</h2>
      <p>Includes inherited shares and cash. The fund comparison uses published Motilal Oswal Nifty 500 Direct Growth NAVs.</p>
      <div className="table-scroll"><table><thead><tr><th>Period</th><th>Main Paper</th><th>Nifty 500 TRI</th><th>Fund NAV</th></tr></thead>
        <tbody>{[daily, first].filter((row,i,all) => all.indexOf(row) === i).map(row =>
          <tr key={row.day}><td>{row.day} to {latest.day}</td>
            {["equity","tri","fund"].map(field => <td key={field}>{latest[field] && row[field] ? percent(latest[field]/row[field]-1) : "—"}</td>)}
          </tr>)}</tbody>
      </table></div>
      <details><summary>NSE reconciliation history</summary>
        <div className="table-scroll"><table><thead><tr><th>Day</th><th>Last estimate</th><th>Official</th><th>Difference</th></tr></thead>
          <tbody>{closes.slice().reverse().map(c => <tr key={c.day}><td>{c.day}</td><td>{rupees(c.observed_equity)}</td><td>{rupees(c.equity)}</td><td>{amount(c.correction)}</td></tr>)}</tbody>
        </table></div>
      </details>
    </section>}
  </>;
}
