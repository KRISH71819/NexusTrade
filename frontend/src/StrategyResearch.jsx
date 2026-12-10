import { useState } from "react";
import { dateTime, pct, rupees } from "./format";

export const bookNames = {
  paper: "Main paper",
  weekly: "Weekly momentum",
  swing: "Swing experiment",
  "swing-technical": "Technical comparison",
  "momentum-reference": "Monthly momentum reference",
  "previous-paper": "Previous paper strategy",
};

export function strategyName(version) {
  const [base, ...variants] = (version || "monthly-momentum").split("+");
  const label = {
    "monthly-momentum": "Monthly momentum",
    "weekly-momentum": "Weekly momentum",
    "swing-v1": "Swing",
    "swing-technical": "Technical comparison",
    "opening-range-breakout-v1": "Opening-range breakout",
    "signal-monitoring": "Monitoring and position protection",
  }[base] || base;
  return [label, ...variants.map((value) => ({
    "guidance-pause-3": "three-session guidance pause",
    "confirmation-volume-2": "2× volume confirmation",
  })[value] || value)].join(" · ");
}

export function Disclosure({ item, children }) {
  return (
    <div className="strategy-disclosure">
      <small>{item.source || "Public disclosure"} · {dateTime(item.published)} IST</small>
      {item.url?.toLowerCase().startsWith("https://") && (
        <a href={item.url} target="_blank" rel="noreferrer">
          {item.title || item.kind?.replaceAll("_", " ") || "Open source"}
        </a>
      )}
      {item.evidence && <blockquote>{item.evidence}</blockquote>}
      {item.first_seen && <small>First seen {dateTime(item.first_seen)} IST</small>}
      {children}
    </div>
  );
}

const checks = {
  matched_sessions: "60 matched sessions",
  changed_decisions: "20 sessions with changed decisions",
  both_halves: "Outperformance in both halves",
  cost_stress: "Outperformance at double modeled costs",
  drawdown: "Drawdown at or below the main strategy",
  technical_comparison: "Outperformance over technical comparison",
  benchmark_available: "Nifty 500 total-return coverage",
  reconciled: "Reconciled paper balances",
};

function Comparison({ score }) {
  return (
    <>
      <p>
        {score.matched} matched sessions · {score.changed} sessions with changed decisions
        {score.benchmark_pct != null && <> · Nifty 500 TRI {pct(score.benchmark_pct)}</>}
      </p>
      {score.end && <p>Evidence from {score.start} to {score.end}.</p>}
      <div className="table-scroll">
        <table>
          <thead><tr>
            <th>Paper strategy</th><th>Net return</th><th>Double costs</th>
            <th>Drawdown</th><th>Fees</th><th>Turnover</th><th>Average exposure</th>
          </tr></thead>
          <tbody>
            {Object.entries(score.metrics).map(([name, row]) => (
              <tr key={name}>
                <td>{{ reference: "Main paper", swing: "Swing experiment", technical: "Technical comparison" }[name]}</td>
                <td>{pct(row.return_pct)}</td>
                <td>{pct(score.stressed_net_pct[name])}</td>
                <td>{pct(row.max_drawdown_pct)}</td>
                <td>{rupees(score.fees_paise[name])}</td>
                <td>{rupees(score.turnover_paise[name])}</td>
                <td>{pct(score.mean_exposure_pct[name])}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <ul className="strategy-checks">
        {Object.entries(score.checks).map(([name, passed]) => (
          <li key={name}><span>{checks[name]}</span><strong>{passed ? "Passed" : "Pending"}</strong></li>
        ))}
      </ul>
      {!!score.unmatched_days.length && (
        <p>Missing paired evidence on {score.unmatched_days.join(", ")}</p>
      )}
    </>
  );
}

function PromotionApproval({ candidate, act, busy }) {
  const [reason, setReason] = useState("");
  return (
    <form onSubmit={(event) => {
      event.preventDefault();
      act("/api/strategy/promotion/approve", { candidate_id: candidate.id, reason: reason.trim() });
    }}>
      <h3>Promotion awaiting approval</h3>
      <p>{strategyName(candidate.version)} qualifies to take over Main paper from {strategyName(candidate.from_version)}. {candidate.reason}</p>
      <p>Approval queues the strategy for an eligible review on a later trading day.</p>
      <div className="controls">
        <label htmlFor="promotion-reason">Reason for approval</label>
        <input id="promotion-reason" value={reason} onChange={(event) => setReason(event.target.value)} required maxLength={500} />
        <button disabled={busy || !reason.trim()}>Approve for Main paper</button>
      </div>
    </form>
  );
}

export default function StrategyResearch({ data, act, busy }) {
  if (data.single_paper) return <SignalTrial data={data} act={act} busy={busy} />;
  if (!data.strategy) return null;
  const { trial, active, score, transition, promotion_review: candidate } = data.strategy;
  const inputs = data.strategy_inputs || {};
  const macro = inputs.macro || {};
  const history = [...(data.strategy_history || [])].sort((a, b) => b.at.localeCompare(a.at));
  return (
    <>
      <section>
        <div className="decision-head">
          <h2>Paper strategy experiments</h2>
          <span className="mode-tag">{strategyName(active)} active</span>
        </div>
        <p>{trial
          ? `${strategyName(trial.version)} · ${trial.status} since ${trial.start}`
          : "The experiment starts from a sealed paper portfolio."}</p>
        {transition && (
          <p>{transition.action === "promotion" && !transition.approval
            ? "Waiting for a fresh assessment before operator approval."
            : `Queued ${transition.action} to ${strategyName(transition.version)} at the next eligible review.`}</p>
        )}
        {transition?.approval && <p>Approval reason · {transition.approval.reason}</p>}
        {score?.start === trial?.start && score && <Comparison score={score} />}
        {candidate && <PromotionApproval key={candidate.id} candidate={candidate} act={act} busy={busy} />}
        {history.length > 0 && (
          <details>
            <summary>Strategy changes and research proposals</summary>
            <ul className="strategy-checks">
              {history.map((entry) => (
                <li key={entry.at + (entry.id || entry.proposal || "proposal")}>
                  <span>{dateTime(entry.at)} IST · {entry.status === "approved" ? "promotion approved" : entry.action || entry.status}</span>
                  <strong>{entry.proposal || strategyName(entry.strategy || entry.version)}{(entry.approval?.reason || entry.reason) && ` · ${entry.approval?.reason || entry.reason}`}</strong>
                </li>
              ))}
            </ul>
          </details>
        )}
      </section>
      <section>
        <h2>Market and disclosure inputs</h2>
        {inputs.last_poll && <p>Disclosures checked {dateTime(inputs.last_poll)} IST</p>}
        <dl className="strategy-context">
          {[
            ["S&P 500", macro.sp500],
            ["India VIX", macro.india_vix],
            ["Brent", macro.brent],
            ["USD/INR", macro.usd_inr],
          ].map(([label, item]) => (
            <div key={label}><dt>{label}</dt>
              <dd>{item ? <>{item.value} · {pct(item.change * 100)} <small>{item.day}</small></> : "Unavailable"}</dd>
            </div>
          ))}
        </dl>
        {inputs.coverage?.fundamentals != null && (
          <p>{inputs.coverage.fundamentals} listed stocks with verified quarterly comparisons · {inputs.coverage.awaiting_classification ?? 0} disclosures awaiting classification</p>
        )}
        {!!inputs.coverage?.unavailable?.length && <p>Unavailable feeds · {inputs.coverage.unavailable.join(", ")}</p>}
        {!!macro.policy?.length && <details>
          <summary>Central bank and government releases</summary>
          {macro.policy.map((item) => <Disclosure key={item.url + item.published} item={item} />)}
        </details>}
        {!!inputs.events?.length && <details open>
          <summary>Verified events</summary>
          {inputs.events.map((item) => <Disclosure key={item.id} item={item} />)}
        </details>}
        {!!inputs.reviews?.length && <details>
          <summary>Disclosures needing review</summary>
          {inputs.reviews.map((item) => (
            <Disclosure key={item.id} item={item}><small>{item.reason}</small></Disclosure>
          ))}
        </details>}
      </section>
      {!!data.disclosure_reductions?.length && <section>
        <h2>Disclosure-triggered reductions</h2>
        {data.disclosure_reductions.map((row) => (
          <Disclosure key={row.at + row.key} item={row.evidence}>
            <p>{dateTime(row.at)} IST · Reduced position target to {row.target_qty} shares. Fills appear in Activity.</p>
          </Disclosure>
        ))}
      </section>}
    </>
  );
}

function SignalTrial({ data, act, busy }) {
  const [reason, setReason] = useState("");
  if (data.book !== "paper") return null;
  const { historical, forward, approval } = data.signal_trial || {};
  const historicalRows = Object.entries(historical?.comparisons?.["1000000"] || {});
  return <section>
    <h2>Main Paper strategy trial</h2>
    <p>{strategyName(data.state.strategy || "signal-monitoring")}</p>
    {!historical && <p>Waiting for a historical replay with matched NSE market data.</p>}
    {historical && <p>Historical replay · {historical.matched} matched sessions · {historical.passed ? "Passed" : "Checks pending or failed"}</p>}
    {historicalRows.length > 0 && <div className="table-scroll">
      <table>
        <thead><tr><th>Comparison</th><th>Matched sessions</th><th>Comparison return</th><th>Breakout return</th><th>Breakout drawdown</th></tr></thead>
        <tbody>{historicalRows.map(([name, row]) => <tr key={name}>
          <td>{name === "vwap" ? "VWAP mean reversion" : name}</td><td>{row.matched}</td>
          <td>{pct(row.reference.return_pct)}</td><td>{pct(row.candidate.return_pct)}</td><td>{pct(row.candidate.max_drawdown_pct)}</td>
        </tr>)}</tbody>
      </table>
    </div>}
    {historical?.passed && !approval && <form onSubmit={(event) => {
      event.preventDefault();
      act("/api/strategy/promotion/approve", { candidate_id: historical.id, reason: reason.trim() });
    }}>
      <label htmlFor="signal-trial-reason">Reason for approving the paper trial</label>
      <div className="controls">
        <input id="signal-trial-reason" required maxLength={500} value={reason}
          onChange={(event) => setReason(event.target.value)} />
        <button disabled={busy || !reason.trim()}>Approve Main Paper trial</button>
      </div>
    </form>}
    {approval && <p>{data.state.breakout_started ? `Trial started ${data.state.breakout_started}.` : "Approved for the next NSE session."}</p>}
    {forward && <p>{forward.matched} of 60 matched sessions · {forward.changed} of 20 sessions with different decisions
      {forward.complete && (forward.passed ? " · Passed" : " · Requires review")}</p>}
  </section>;
}
