import { useEffect, useMemo, useState } from "react";
import { ArrowUpRight } from "lucide-react";
import { request } from "./api";
import { marketHref } from "./Market";
import { dateTime, pct, rupees } from "./format";
import { sessionDay } from "./equityHistory";
import { Disclosure, strategyName } from "./StrategyResearch";

const gateLabels = {
  complete: "Allocation reviewed",
  data: "Market inputs incomplete",
  scheduled: "Waiting for the review window",
  missed: "Review window closed",
  restricted: "Portfolio controls are restricting allocation",
  quotes: "Waiting for fresh quotes",
  pending: "Review pending",
};

function readable(value) {
  return value?.replaceAll("_", " ") ?? "—";
}

export function DecisionBrief({ gate, state, review }) {
  return (
    <section className="decision-brief" aria-labelledby="session-decision">
      <div>
        <div className="decision-head">
          <h2 id="session-decision">Allocation status</h2>
          <a href="#rankings">
            Inspect rankings <ArrowUpRight size={15} aria-hidden="true" />
          </a>
        </div>
        <strong className="decision-state">
          {gate?.state === "complete" && sessionDay(review?.at) !== gate.day
            ? "No allocation scheduled"
            : gate?.state === "complete" && review?.timing === "recovery"
              ? "Allocation recovered later in the session"
            : gateLabels[gate?.state] || "Waiting for an exchange session"}
        </strong>
        {gate && (
          <p>{gate.issues.length ? gate.issues.join(" · ") : state.reason}</p>
        )}
        {gate?.quote_blockers.length > 0 && (
          <details>
            <summary>
              {gate.quote_blockers.length} stocks without fresh quotes
            </summary>
            <p>{gate.quote_blockers.join(", ")}</p>
          </details>
        )}
      </div>
      <dl className="decision-clock">
        <div>
          <dt>Review window (IST)</dt>
          <dd>
            {gate
              ? `${dateTime(gate.opens)} to ${dateTime(gate.closes)}`
              : "Pending exchange calendar"}
            {gate?.recovery_closes && <small>Paper recovery until {dateTime(gate.recovery_closes)} IST</small>}
          </dd>
        </div>
        <div>
          <dt>Risk state</dt>
          <dd>{readable(state.risk)}</dd>
        </div>
        <div>
          <dt>Last allocation (IST)</dt>
          <dd>{review ? dateTime(review.at) : "Awaiting first review"}</dd>
        </div>
      </dl>
    </section>
  );
}

function EvidenceSteps({ decision, count }) {
  return (
    <dl className="evidence-steps">
      {[
        ["Constituents", decision.expected, decision.expected],
        ["Eligible to rank", decision.eligible, decision.expected],
        ["Selected", decision.selected, decision.eligible],
        ["Orders planned", count, Math.max(count, decision.rows.length)],
      ].map(([label, n, total]) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>
            {n} <span>/ {total}</span>
          </dd>
          <meter
            min="0"
            max={Math.max(1, total)}
            value={n}
            aria-label={label}
          />
        </div>
      ))}
    </dl>
  );
}

function StockEvidence({ row, decision }) {
  if (!row)
    return <p className="empty">Select a stock to inspect its evidence.</p>;
  const trade = row.trade;
  const signals = trade?.signals || row.signals;
  return (
    <div className="stock-evidence">
      <h3><a className="symbol-link" href={marketHref(row.key)}>{row.symbol}</a></h3>
      <div className="stock-meta">
        {row.sector || "Listing data"}
        {row.rank ? ` · Rank ${row.rank}` : ""}
      </div>
      <p className="stock-verdict">{row.reason}</p>
      {signals && (
        <>
          <dl>
            <div><dt>Momentum contribution</dt><dd>{(signals.momentum * 50).toFixed(1)} points</dd></div>
            <div><dt>Sector strength contribution</dt><dd>{(signals.relative_percentile * 25).toFixed(1)} points</dd></div>
            <div><dt>Fundamentals contribution</dt><dd>{(signals.fundamentals * 25).toFixed(1)} points{!signals.financials && " · neutral"}</dd></div>
            <div><dt>News contribution</dt><dd>{(signals.news_points * 100).toFixed(1)} points</dd></div>
            <div><dt>Adjusted close / 50-day average</dt><dd>{signals.close.toFixed(2)} / {signals.sma50.toFixed(2)}</dd></div>
            {signals.financials && <div><dt>Quarterly revenue / profit growth</dt><dd><a href={signals.financials.url} target="_blank" rel="noreferrer">{pct(100 * signals.financials.revenue_growth)} / {pct(100 * signals.financials.profit_growth)}</a></dd></div>}
          </dl>
          {signals.event && <Disclosure item={signals.event} />}
          {trade?.exit_signal && <p>{trade.exit_signal}</p>}
        </>
      )}
      {row.exclusion ? (
        row.exclusion.input_error && (
          <p>Input check · {row.exclusion.input_error}</p>
        )
      ) : (
        <dl>
          <div>
            <dt>6-month return</dt>
            <dd>
              {pct(row.candidate?.six == null ? null : row.candidate.six * 100)}
            </dd>
          </div>
          <div>
            <dt>12-month return</dt>
            <dd>
              {pct(
                row.candidate?.twelve == null
                  ? null
                  : row.candidate.twelve * 100,
              )}
            </dd>
          </div>
          <div>
            <dt>Annualized volatility</dt>
            <dd>
              {pct(
                row.candidate?.volatility == null
                  ? null
                  : row.candidate.volatility * 100,
              )}
            </dd>
          </div>
          {trade && (
            <>
              <div>
                <dt>Selection</dt>
                <dd>
                  {
                    {
                      entry: "New ranked entrant",
                      retain: "Existing holding retained",
                      exit: "Outside the final target set",
                    }[trade.selection]
                  }
                </dd>
              </div>
              <div>
                <dt>Owned → target</dt>
                <dd>
                  {trade.owned} → {trade.target} shares
                </dd>
              </div>
              <div>
                <dt>Planned order</dt>
                <dd>
                  {trade.qty
                    ? `${trade.action.toUpperCase()} ${trade.qty} at ${rupees(trade.limit)} limit`
                    : "No order"}
                </dd>
              </div>
              <div>
                <dt>Bid–ask spread</dt>
                <dd>
                  {trade.spread_bps} bps · limit {decision.spread_limit_bps}
                </dd>
              </div>
              <div>
                <dt>Quote (IST)</dt>
                <dd>{dateTime(trade.quote_at)}</dd>
              </div>
              {trade.order_id && <div>
                <dt>Simulated fills</dt>
                <dd>{trade.fills?.length
                  ? trade.fills.map((fill) => <span className="fill-detail" key={fill.id}>{fill.qty} at {rupees(fill.price)} · {dateTime(fill.at)} IST</span>)
                  : "No recorded fill"}
                  {trade.cancelled_reason && <small className="fill-detail">Remainder cancelled · {trade.cancelled_reason}</small>}
                </dd>
              </div>}
            </>
          )}
        </dl>
      )}
    </div>
  );
}

export default function DecisionReview({ book, token, reviews, snapshot, selectedKey }) {
  const [reviewAt, chooseReview] = useState("current");
  const [filter, setFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [selected, select] = useState(selectedKey || "");
  const [maxRows, setMaxRows] = useState(35);
  const [retry, setRetry] = useState(0);
  const [response, setResponse] = useState(null);
  const at = reviewAt;
  const currentSnapshot = at === "current" ? snapshot : "";
  useEffect(() => {
    const abort = new AbortController();
    request(
      `/api/decisions?book=${encodeURIComponent(book)}&at=${encodeURIComponent(at)}`,
      token,
      { signal: abort.signal },
    )
      .then((data) => setResponse({ at, data, retry, currentSnapshot }))
      .catch((error) => {
        if (!abort.signal.aborted)
          setResponse({ at, error: error.message, retry, currentSnapshot });
      });
    return () => abort.abort();
  }, [at, book, token, retry, currentSnapshot]);

  const reading =
    response?.at === at &&
    response?.retry === retry &&
    response?.currentSnapshot === currentSnapshot
      ? response
      : null;
  const report = reading?.data?.review;
  const decision = report?.decision;
  const preview = reading?.data?.snapshot;
  const rows = useMemo(() => {
    if (!decision && !preview) return [];
    const trades = new Map((decision?.rows || []).map((row) => [row.key, row]));
    const blocks = new Map((decision?.entry_exclusions || []).map((row) => [row.key, row]));
    const candidates = reading.data.ranked.length
      ? reading.data.ranked
      : (decision?.rows || []).map((row) => ({
          member: { key: row.key, symbol: row.symbol, sector: row.sector },
          rank: row.rank,
        }));
    return [
      ...candidates.map((candidate) => {
        const trade = trades.get(candidate.member.key);
        const block = blocks.get(candidate.member.key);
        return {
          key: candidate.member.key,
          symbol: candidate.member.symbol,
          sector: candidate.member.sector,
          rank: candidate.rank,
          candidate,
          trade,
          signals: block,
          action: trade?.action || (block ? "blocked" : decision ? "outside" : "ranked"),
          reason:
            trade?.reason ||
            block?.entry_block ||
            (decision
              ? "Outside the ranked target set"
              : "No per-stock allocation recorded for this view"),
        };
      }),
      ...reading.data.exclusions.map((exclusion) => ({
        key: exclusion.key,
        symbol: exclusion.stock,
        action: "excluded",
        reason: exclusion.reason,
        exclusion,
      })),
    ];
  }, [reading, decision, preview]);
  const filtered = useMemo(() => {
    const query = search.trim().toUpperCase();
    return rows.filter(
      (row) =>
        (filter === "all" ||
          (filter === "orders"
            ? row.trade?.order_id
            : row.action === filter)) &&
        (!query ||
          `${row.symbol} ${row.sector || ""}`.toUpperCase().includes(query)),
    );
  }, [rows, filter, search]);
  const focus = filtered.find(({ key }) => key === selected) || (!selectedKey || selected !== selectedKey ? filtered[0] : null);

  return (
    <section className="allocation-review" aria-labelledby="allocation-title">
      <div className="decision-head">
        <h2 id="allocation-title">Allocation review</h2>
        <div className="review-select">
          <label htmlFor="allocation-view">View</label>
          <select
            id="allocation-view"
            value={at}
            onChange={(e) => {
              chooseReview(e.target.value);
              select("");
              setFilter("all");
            }}
          >
            <option value="current">Current snapshot</option>
            {reviews.slice(0, 50).map((r) => (
              <option key={r.at} value={r.at}>
                Allocation · {dateTime(r.at)} IST
              </option>
            ))}
          </select>
        </div>
      </div>
      {!reading && (
        <p role="status" className="empty">
          Loading allocation evidence…
        </p>
      )}
      {reading?.error && (
        <p role="alert" className="error">
          {reading.error}{" "}
          <button onClick={() => setRetry(retry + 1)}>Retry</button>
        </p>
      )}
      {reading?.data && !decision && !preview && (
        <p className="empty">
          {report
            ? "Read the summary of this older review in Activity."
            : "Waiting for the first prior-session snapshot."}
        </p>
      )}
      {(decision || preview) && (
        <>
          {decision ? (
            <>
              <p className="allocation-result">{report.reason}</p>
              <EvidenceSteps decision={decision} count={report.targets} />
              <p className="policy-line">
                Bars through <strong>{decision.cutoff}</strong> ·{" "}
                {decision.source} · {decision.strategy
                  ? `Up to ${decision.max_positions} stocks after entry checks`
                  : `Entries through rank ${decision.entry_rank}`} ·
                Retained through rank {decision.retention_rank} ·{" "}
                {pct(decision.risk_scale * 100)} risk budget
              </p>
              {decision.strategy && <p className="policy-line">
                {strategyName(decision.strategy)} · Evidence through {dateTime(decision.evidence_cutoff)} IST
                {" · "}{pct(decision.market.breadth * 100)} above the 50-day average
                {" · "}{decision.market.buy_scale === 0.5
                  ? `Half-sized new buys (${[
                    decision.market.domestic_stress && "weak domestic breadth and trend",
                    decision.market.global_stress && "US decline and rising India VIX",
                  ].filter(Boolean).join(", ")})`
                  : "Normal sizing"}
                {" · "}{decision.policy_changes?.length || 0} decisions differ from the comparison
              </p>}
            </>
          ) : (
            <p>
              Session <strong>{preview.day}</strong> · {reading.data.ranked.length} of {preview.expected} eligible · Finalized bars
              through <strong>{preview.prior}</strong> · {preview.source}
            </p>
          )}
          {reading.data.closing_source && (
            <p className="policy-line">
              NSE final closes supplied{" "}
              {reading.data.closing_source.equities_supplemented} equity marks
              {reading.data.closing_source.index_supplemented
                ? " and the Nifty 500 close"
                : ""}
              .
            </p>
          )}
          <div className="decision-tools">
            <div>
              <label htmlFor="allocation-search">Find a stock</label>
              <input
                id="allocation-search"
                type="search"
                value={search}
                onChange={(e) => {
                  setSearch(e.target.value);
                  setMaxRows(35);
                }}
              />
            </div>
            <div>
              <label htmlFor="allocation-filter">Decision</label>
              <select
                id="allocation-filter"
                value={filter}
                onChange={(e) => {
                  setFilter(e.target.value);
                  setMaxRows(35);
                }}
              >
                <option value="all">All stocks</option>
                {decision ? (
                  <>
                    <option value="orders">Planned orders</option>
                    <option value="hold">No order</option>
                    <option value="outside">Outside target set</option>
                    {decision.strategy && <option value="blocked">Entry blocked</option>}
                  </>
                ) : (
                  <option value="ranked">Eligible stocks</option>
                )}
                <option value="excluded">Excluded by data</option>
              </select>
            </div>
          </div>
          <div className="decision-grid">
            <div
              className="decision-list"
              aria-label="Stocks in the allocation review"
            >
              <div className="decision-row decision-columns">
                <span>Rank</span>
                <span>Stock</span>
                <span>Score</span>
                <span>Decision</span>
              </div>
              {filtered.slice(0, maxRows).map((row) => (
                <button
                  type="button"
                  key={row.key}
                  className="decision-row"
                  onClick={() => select(row.key)}
                  aria-pressed={focus?.key === row.key}
                >
                  <span>{row.rank ?? "—"}</span>
                  <strong>{row.symbol}</strong>
                  <span>
                    {row.candidate?.score == null
                      ? "—"
                      : row.candidate.score.toFixed(3)}
                  </span>
                  <span className={`decision-action ${row.action}`}>
                    {{
                      outside: "Outside",
                      excluded: "Excluded",
                      hold: "No order",
                    }[row.action] || row.action.toUpperCase()}
                  </span>
                </button>
              ))}
              {!filtered.length && (
                <p className="empty">No stocks match the selected filters.</p>
              )}
              {filtered.length > maxRows && (
                <button
                  className="show-stocks"
                  onClick={() => setMaxRows(maxRows + 50)}
                >
                  Show more · {filtered.length - maxRows} remaining
                </button>
              )}
            </div>
            {selectedKey && selected === selectedKey && !focus
              ? <p className="empty">This symbol has no record in the selected review. Choose another stock or review.</p>
              : <StockEvidence row={focus} decision={decision} />}
          </div>
        </>
      )}
    </section>
  );
}
