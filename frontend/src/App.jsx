import { PaperStatus, Protection, SignalLog } from "./Adaptive";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  Activity,
  ArrowDownUp,
  BookOpen,
  CandlestickChart,
  ChartNoAxesCombined,
  Layers3,
  LockKeyhole,
  ShieldCheck,
  LogOut,
} from "lucide-react";
import { request } from "./api";
import EquityChart from "./EquityChart";
import Dhan from "./Dhan";
import { equityHistory, periodPnl } from "./equityHistory";
import DecisionReview, { DecisionBrief } from "./DecisionReview";
import Market, { marketHref } from "./Market";
import StrategyResearch, { bookNames, strategyName } from "./StrategyResearch";
import { dateTime, pct, rupees } from "./format";

const tabs = [
  ["Market", CandlestickChart],
  ["Portfolio", ChartNoAxesCombined],
  ["Rankings", Layers3],
  ["Activity", ArrowDownUp],
  ["Research", BookOpen],
  ["Dhan", ShieldCheck],
];

function currentRoute() {
  const [hash, query] = window.location.hash.slice(1).split("?");
  const page = hash === "overview" ? "portfolio" : hash;
  return {
    tab: tabs.find(([name]) => page === name.toLowerCase())?.[0] || "Market",
    stock: new URLSearchParams(query).get("stock"),
  };
}

function Table({ heads, rows, empty }) {
  if (!rows.length) return <p className="empty">{empty}</p>;
  return (
    <div className="table-scroll">
      <table>
        <thead>
          <tr>
            {heads.map((h) => (
              <th key={h}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map(({ id, cells }) => (
            <tr key={id}>
              {cells.map((c, i) => (
                <td key={i}>{c}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Login({ submit, error, busy }) {
  const [value, setValue] = useState("");
  return (
    <main className="login">
      <section>
        <div className="brand">
          <Activity /> NexusTrade
        </div>
        <h1>Private trading workspace</h1>
        <p>
          Connect to your paper portfolio with the operator token from your
          backend.
        </p>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            submit(value.trim());
          }}
        >
          <label htmlFor="access">Operator token</label>
          <input
            id="access"
            type="password"
            autoComplete="current-password"
            value={value}
            onChange={(e) => setValue(e.target.value)}
            required
          />
          {error && (
            <p role="alert" className="error">
              {error}
            </p>
          )}
          <button className="primary" disabled={busy || !value.trim()}>
            <LockKeyhole size={16} />
            {busy ? "Connecting…" : "Open workspace"}
          </button>
        </form>
      </section>
    </main>
  );
}

function DhanAccount({ account }) {
  return (
    <section>
      <div className="section-title">
        <h2>Dhan account</h2>
        <span>{dateTime(account.at)} IST</span>
      </div>
      <p>{account.reason || "Account reconciled at the time shown above."}</p>
      {account.quote_source && <p>Quotes from {account.quote_source} · {account.market_open
        ? (account.feed_current ? "Signal feed connected" : "Waiting for current signals")
        : "Outside the trading window"}</p>}
      {account.last_scan && <p>Last scan {dateTime(account.last_scan)} IST · {account.scan_status}</p>}
      {account.risk_summary && <p>Managed risk to stops {rupees(account.risk_summary.planned_loss)} ·
        Budget {rupees(account.risk_summary.total_limit)} · {account.risk}</p>}
      <p>
        Available delivery cash <b>{rupees(account.cash)}</b> · Managed market
        value <b>{rupees(account.managed_value)}</b> · Unresolved orders{" "}
        <b>{account.unresolved ?? "—"}</b>
      </p>
      <Table
        heads={["Managed holding", "Shares", "Last mark", "Market value"]}
        empty="No current marks for managed Dhan holdings."
        rows={Object.entries(account.positions || {}).map(([key, holding]) => ({
          id: key,
          cells: [
            holding.symbol,
            holding.qty,
            rupees(holding.mark),
            rupees(holding.qty * holding.mark),
          ],
        }))}
      />
    </section>
  );
}

function SessionAudit({ audit }) {
  let observation = "Incomplete market observation";
  if (audit.forward_observed) observation = "Market session observed";
  else if (audit.observed) observation = "Replay observation";

  return (
    <section>
      <div className="section-title">
        <h2>{bookNames[audit.book]} session audit</h2>
        <span>{audit.day}</span>
      </div>
      <p>{observation}</p>
      {audit.review_timing === "recovery" && <p>Allocation recovered later in the session.</p>}
      {audit.review_status === "missed_window" && audit.review_reason && <p>{audit.review_reason}</p>}
      <Table
        heads={["Measure", "Recorded", "Comparison"]}
        rows={[
          {
            id: "coverage",
            cells: [
              "Eligible universe",
              audit.eligible ?? "—",
              audit.expected == null ? "—" : `${audit.expected} expected`,
            ],
          },
          {
            id: "exposure",
            cells: [
              "Equity exposure",
              pct(audit.exposure_pct),
              audit.intended_exposure_pct == null
                ? "No allocation recorded"
                : `${pct(audit.intended_exposure_pct)} planned`,
            ],
          },
          {
            id: "orders",
            cells: [
              "Orders fully filled",
              audit.filled_orders,
              `${audit.submitted} submitted`,
            ],
          },
          {
            id: "pnl",
            cells: [
              "Session P&L",
              rupees(audit.net_pnl_paise),
              `${rupees(audit.fill_fees_paise)} simulated fees`,
            ],
          },
        ]}
      />
      {audit.issues.length > 0 && <p>{audit.issues.join(" · ")}</p>}
    </section>
  );
}

function ResearchReport({ report }) {
  if (!report) return <p className="empty">The report is scheduled after the exchange closes.</p>;
  const deferred = report.status === "deferred";
  const attempts = deferred ? report.attempts : report.earlier_attempts;
  return (
    <>
      {deferred ? (
        <p role="status">The AI report for {report.day} is pending. Next retry after {dateTime(report.retry_at)} IST.</p>
      ) : (
        <>
          <p>{report.provider} · {report.model} · {report.day}</p>
          <p className="report">{report.text}</p>
          {report.proposal && <p>Proposed test · {strategyName("swing-v1+" + report.proposal)}</p>}
        </>
      )}
      {attempts?.length > 0 && (
        <details open={deferred || undefined}>
          <summary>Provider attempts</summary>
          <ul>{attempts.map(({ provider, reason }) => <li key={`${provider}/${reason}`}>{provider} · {reason}</li>)}</ul>
        </details>
      )}
    </>
  );
}

export default function App() {
  const [token, setToken] = useState("");
  const [book, setBook] = useState("paper");
  const [route, setRoute] = useState(currentRoute);
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [chartRange, setChartRange] = useState("Session");
  const [liveForm, setLiveForm] = useState(false);
  const [selectedAccount, setSelectedAccount] = useState("");
  const [cap, setCap] = useState("");
  const [restart, setRestart] = useState(false);
  const version = useRef(0);
  useEffect(() => {
    const sync = () => setRoute(currentRoute());
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);
  const load = useCallback(
    async (key = token, target = book) => {
      const rev = ++version.current;
      const result = await request(
        "/api/dashboard?book=" + encodeURIComponent(target),
        key,
      );
      if (rev !== version.current) return;
      if (result.book !== target) {
        throw new Error("The dashboard returned data for a different book.");
      }
      setData(result);
      setError("");
    },
    [token, book],
  );
  async function login(value) {
    setBusy(true);
    try {
      await load(value);
      setToken(value);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    if (!token) return;
    let alive = true,
      timer;
    async function refresh() {
      try {
        await load();
      } catch (e) {
        if (alive) {
          setError(e.message);
          if (e.status === 401) {
            setToken("");
            setData(null);
          }
        }
      }
      if (alive) timer = setTimeout(refresh, 5000);
    }
    refresh();
    return () => {
      alive = false;
      ++version.current;
      clearTimeout(timer);
    };
  }, [load, token]);
  async function act(path, payload) {
    setError("");
    setBusy(true);
    try {
      await request(path, token, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      await load();
      return true;
    } catch (e) {
      setError(e.message);
      return false;
    } finally {
      setBusy(false);
    }
  }
  if (!token || !data)
    return <Login submit={login} error={error} busy={busy} />;
  const s = data.state;
  const held = Object.entries(s.positions);
  const marketValue = data.valuation?.day === s.last_session && data.valuation?.official != null
    ? data.valuation.official : s.equity;
  const profits = marketValue - s.initial;
  const news = data.news[0]?.items || [];
  const isPaper = data.book === "paper";
  const switchingBook = data.book !== book;
  const { tab, stock } = route;
  const broker = data.live.account;
  const limit = Math.floor((broker?.locked_cap || broker?.cash || 0) / 100);
  const needsReview = broker?.risk === "reduce_only" && !broker?.locked_cap;
  const canArm = data.live.enabled && selectedAccount && selectedAccount === broker?.account_key
    && Number.isSafeInteger(Number(cap)) && Number(cap) >= 1 && Number(cap) <= limit
    && (!broker?.locked_cap || Number(cap) === limit) && (!needsReview || restart);
  return (
    <div className="app">
      <header className="shellbar">
        <div className="brand">
          <Activity /> NexusTrade
        </div>
        <nav aria-label="Workspace">
          {tabs.map(([label, Icon]) => (
            <a
              key={label}
              className={tab === label ? "active" : ""}
              aria-current={tab === label ? "page" : undefined}
              href={`#${label.toLowerCase()}`}
            >
              <Icon size={18} aria-hidden="true" />
              {label}
            </a>
          ))}
        </nav>
        <div className="shell-actions">
          {data.single_paper ? (
            book === "paper" ? <span className="mode-tag">Main Paper</span>
              : <button className="plain" disabled={busy} onClick={() => {
                ++version.current;
                setBook("paper");
              }}>Back to Main Paper</button>
          ) : <select
            aria-label="Portfolio book"
            value={book}
            disabled={busy}
            onChange={(e) => {
              ++version.current;
              setError("");
              setLiveForm(false);
              setBook(e.target.value);
            }}
          >
            {(data.books || ["paper", "weekly"]).map((name) => (
              <option key={name} value={name}>{bookNames[name]}</option>
            ))}
          </select>}
          <span className={"mode-tag " + (data.mode === "live" ? "live-tag" : "")}>{data.mode === "live" ? "Dhan Live" : "Paper"}</span>
          <button
            className="plain"
            aria-label="Sign out"
            title="Sign out"
            onClick={() => {
              ++version.current;
              setToken("");
              setLiveForm(false);
              setCap("");
              setData(null);
              setError("");
            }}
          >
            <LogOut size={16} />
          </button>
        </div>
      </header>
      {switchingBook ? (
        <main className="main journal-main" aria-busy={!error}>
          {error ? (
            <div className="notice error" role="alert">Could not load {bookNames[book]}. {error}</div>
          ) : (
            <div className="notice" role="status">Loading {bookNames[book]}…</div>
          )}
        </main>
      ) : (
      <main className={tab === "Market" ? "main market-main" : "main journal-main"}>
        {error && (
          <div role="alert" className="notice error">
            {error}
          </div>
        )}
        {data.mode === "live" && (
          <div className="notice" role="status">
            <b>Dhan Live is armed.</b> Limit {rupees(data.live.cap)} · Broker cash{" "}
            {rupees(data.live.account?.cash)} · Open broker orders{" "}
            {data.live.account?.open_orders ?? "—"} · Last reconciled{" "}
            {dateTime(data.live.account?.at)} IST.{" "}
            {!data.live.enabled && <strong>{data.live.reason} </strong>}
            {data.live.panel?.buys_paused && <b>New Dhan buys are paused. </b>}
            <a href="#dhan">Dhan controls</a>{" · "}
            Returning to Paper stops new submissions. Check remaining positions and orders at Dhan.{" "}
            <button
              disabled={busy}
              onClick={() => act("/api/trading/mode", { mode: "paper" })}
            >
              Return to Paper
            </button>
          </div>
        )}
        {tab !== "Market" && <div className="title"><h1>{tab === "Portfolio" ? "Portfolio overview" : tab}</h1></div>}
        {tab !== "Dhan" && <div className="status trading-status">
          <strong>{bookNames[data.book]}</strong>
          <span>{data.health.worker}</span>
          {tab === "Market" && <><span>{data.valuation?.day === s.last_session && data.valuation?.official != null ? "NSE close" : "Estimate"} <b>{rupees(marketValue)}</b></span><span>Net P&L <b className={profits < 0 ? "loss" : "gain"}>{rupees(profits)}</b></span><span>{held.length} holdings</span></>}
          {data.health.snapshot && (
            <span>Snapshot · {data.health.snapshot}</span>
          )}
          {Object.keys(data.health.errors || {}).length > 0 && (
            <span role="alert">
              Needs attention ·{" "}
              {Object.entries(data.health.errors)
                .map(([job, reason]) => job + " (" + reason + ")")
                .join(", ")}
            </span>
          )}
          <span className="right">Worker update {dateTime(data.health.last_cycle)} IST</span>
        </div>}
        {tab === "Dhan" && <Dhan data={data} token={token} act={act} busy={busy} />}
        {tab === "Market" && <Market data={data} token={token} selectedKey={stock} news={news} />}
        {tab === "Portfolio" && (
          <>
            {s.strategy_seed_day && (
              <p>Started with Main paper’s holdings and cash on {shortDate(s.strategy_seed_day)}.{data.fills.length === 0 && " 0 fills since it started."}</p>
            )}
            {data.single_paper && data.book === "paper" ? <PaperStatus data={data} /> : <DecisionBrief
              gate={
                s.review_gate?.day === data.health.session?.day
                  ? s.review_gate
                  : null
              }
              state={s}
              review={data.review_events[0]}
            />}
            <PortfolioMetrics data={data} />
            {isPaper && data.single_paper && <Protection data={data} />}
            <section>
              <div className="section-bar">
                <h2>Equity history</h2>
                <div className="seg">
                  {["Session", "Daily"].map((x) => (
                    <button
                      className={chartRange === x ? "chosen" : ""}
                      key={x}
                      onClick={() => setChartRange(x)}
                    >
                      {x}
                    </button>
                  ))}
                </div>
              </div>
              <PortfolioEquity data={data} daily={chartRange === "Daily"} />
            </section>
            <section>
              <div className="section-bar">
                <h2>Holdings</h2>
                <span>{held.length} stocks{!data.single_paper && data.allocation_limits && ` · Target up to ${data.allocation_limits.positions}`}</span>
              </div>
              {!data.single_paper && data.allocation_limits && <p>Target per stock {rupees(data.allocation_limits.target_paise)}.</p>}
              <Table
                heads={[
                  "Stock",
                  "Shares",
                  "Last mark",
                  "Market value",
                  "Net unrealized P&L",
                  "Quote time (IST)",
                  ...(data.protection ? ["Stop", "Action"] : []),
                ]}
                empty="The book currently holds cash."
                rows={held.map(([k, p]) => ({
                  id: k,
                  cells: [
                    <><a className="symbol-link" href={marketHref(k)}>{p.symbol}</a>{p.inherited && <small> · Inherited</small>}</>,
                    p.qty,
                    rupees(p.mark),
                    rupees(p.qty * p.mark),
                    rupees(p.qty * p.mark - p.cost),
                    dateTime(s.quote_times[k]),
                    ...(data.protection ? [rupees(p.breakout?.stop ?? p.inherited_stop),
                      p.exit_due || p.decision || (p.inherited ? "Monitor inherited stop" : "Monitoring")] : []),
                  ],
                }))}
              />
            </section>
            <section>
              <h2>Portfolio controls</h2>
              <p>
                Risk state <b>{s.risk}</b> · Operator setting <b>{s.control}</b>
              </p>
              <div className="controls">
                {["normal", "reduce_only", "stopped"].map((a) => (
                  <button
                    key={a}
                    className={s.control === a ? "chosen" : ""}
                    disabled={busy || s.control === a || (data.single_paper && data.book !== "paper")}
                    onClick={() =>
                      act("/api/control?book=" + data.book, { state: a })
                    }
                  >
                    {a === "normal"
                      ? "Resume paper"
                      : a === "reduce_only"
                        ? "Reduce only"
                        : "Stop paper orders"}
                  </button>
                ))}
              </div>
              {s.risk === "reduce_only" && (
                <p>
                  The drawdown limit is latched. Re-arming requires Reduce only,
                  a flat book and reconciled cash. Resume the book separately
                  after review.
                  <button
                    disabled={
                      busy || (data.single_paper && data.book !== "paper") ||
                      s.control !== "reduce_only" ||
                      held.length > 0 ||
                      Object.keys(s.orders).length > 0 ||
                      s.receivables?.length > 0 ||
                      s.cash <= 0 ||
                      s.cash !== s.equity
                    }
                    onClick={() => {
                      if (
                        window.confirm(
                          "Re-arm this paper book using its current cash as the risk baseline?",
                        )
                      ) {
                        act("/api/risk/rearm?book=" + data.book, {});
                      }
                    }}
                  >
                    Re-arm paper risk
                  </button>
                </p>
              )}
              <div className="mode">
                <b>Trading mode</b>
                <span>{data.mode}</span>
                {data.mode === "paper" && (
                  <button
                    disabled={busy || !isPaper}
                    title={data.live.reason}
                    onClick={() => { setRestart(false); setCap(""); setSelectedAccount(data.live.account?.account_key || ""); setLiveForm(true); }}
                  >
                    Switch to Dhan Live
                  </button>
                )}
              </div>
              <small>{data.live.reason} <a href="#dhan">Kill switch, P&L exit and account settings</a></small>
              {liveForm && data.mode === "paper" && (
                <form className="live-activation"
                  onSubmit={(e) => {
                    e.preventDefault();
                    if (!canArm || busy) return;
                    act("/api/trading/mode", {
                      mode: "live",
                      cap_inr: Number(cap),
                      account_key: selectedAccount,
                      confirm_real_orders: true,
                      restart_risk: needsReview && restart,
                    });
                    setLiveForm(false);
                  }}
                >
                  <h3>Dhan Live · Real money</h3>
                  <p>No minimum paper sessions. Real orders use the intraday breakout and pullback rules,
                    a separate cash limit and the registered Dhan worker. Paper holdings stay in simulation.</p>
                  {!data.live.enabled ? <>
                    <p className="budget-note">{data.live.reason}</p>
                    <ol>
                      <li>Register your trading host’s static IP with Dhan.</li>
                      <li>Connect the private worker using <a href="#dhan">Dhan settings and automatic token renewal</a>.</li>
                      <li>Check the account and available cash here before you confirm.</li>
                    </ol>
                  </> : selectedAccount !== data.live.account?.account_key ? <>
                    <p>Account connection changed. Review the updated account before continuing.</p>
                    <button type="button" onClick={() => { setRestart(false); setCap(""); setSelectedAccount(data.live.account.account_key); }}>Review connected account</button>
                  </> : <>
                    <p>Account ending <b>{data.live.account.account_suffix}</b> · Available cash {rupees(data.live.account.cash)}
                      {data.live.account.market_open ? "" : " · Outside the order window"}</p>
                    <p>The strategy can lose money. Live uses the intraday rules even if a different paper version passes review.
                      Confirming authorizes automatic real orders during trading hours until you disarm the worker.
                      Returning to Paper leaves existing positions at Dhan.</p>
                    <label>Capital limit in INR <input required type="number" step="1" min="1"
                      max={limit}
                      value={cap} onChange={e => setCap(e.target.value)} /></label>
                    {broker.locked_cap ? <small>Keep the previous limit of {rupees(broker.locked_cap)} while shares are open.</small> :
                      cap && Number(cap) > limit ? <small role="alert">Limit exceeds available cash.</small> : null}
                    {needsReview && <label><input type="checkbox" checked={restart} onChange={e => setRestart(e.target.checked)} />
                      I reviewed the emergency exit and want to start a new risk period.</label>}
                    <button className="live-confirm" disabled={busy || !canArm}>Confirm real orders</button>
                  </>}
                  <button type="button" onClick={() => { setLiveForm(false); setCap(""); }}>Cancel</button>
                </form>
              )}
            </section>
            {isPaper && data.live.account?.at && (
              <DhanAccount account={data.live.account} />
            )}
          </>
        )}
        {tab === "Rankings" && (
          <>
            <DecisionReview
              key={data.book + "/" + (stock || "")}
              book={data.book}
              token={token}
              reviews={data.review_events}
              snapshot={s.snapshot}
              selectedKey={stock}
            />
            <section>
              <h2>Rankings saved in the book</h2>
              <p>
                See Allocation review for the current strategy ranking and recorded decisions. Snapshot{" "}
                {s.snapshot ? s.snapshot.slice(0, 12) : "pending"}.
              </p>
              <Table
                heads={[
                  "Rank",
                  "Stock",
                  "Sector",
                  "Score",
                  "6-month return",
                  "12-month return",
                  "Volatility",
                ]}
                empty="Waiting for a complete prior-session snapshot."
                rows={s.ranks.map((r) => ({
                  id: r.member.key,
                  cells: [
                    r.rank,
                    <a className="symbol-link" href={marketHref(r.member.key)}>{r.member.symbol}</a>,
                    r.member.sector,
                    r.score.toFixed(3),
                    pct(r.six * 100),
                    pct(r.twelve * 100),
                    pct(r.volatility * 100),
                  ],
                }))}
              />
            </section>
          </>
        )}
        {tab === "Activity" && (
          <>
            <section>
              <h2>Open orders</h2>
              <Table
                heads={["Stock", "Side", "Remaining", "Limit", "Expires (IST)"]}
                empty="No open orders."
                rows={Object.values(s.orders).map((o) => ({
                  id: o.id,
                  cells: [
                    <a className="symbol-link" href={marketHref(o.key)}>{o.symbol}</a>,
                    o.side,
                    o.remaining,
                    rupees(o.limit),
                    dateTime(o.expires),
                  ],
                }))}
              />
            </section>
            <section>
              <h2>Confirmed fills</h2>
              <Table
                heads={[
                  "Time (IST)",
                  "Stock",
                  "Side",
                  "Shares",
                  "Fill price",
                  "Fees",
                ]}
                empty="No confirmed fills yet."
                rows={data.fills.map((f) => ({
                  id: f.id,
                  cells: [
                    dateTime(f.at),
                    <a className="symbol-link" href={marketHref(f.key)}>{f.symbol}</a>,
                    f.side,
                    f.qty,
                    rupees(f.price),
                    rupees(Object.values(f.fees).reduce((a, b) => a + b, 0)),
                  ],
                }))}
              />
            </section>
            <section>
              <h2>Order history</h2>
              <Table
                heads={[
                  "Time (IST)",
                  "Stock",
                  "Side",
                  "Shares",
                  "Event",
                  "Reason",
                ]}
                empty="No order events recorded."
                rows={data.order_events.map((o) => ({
                  id: `${o.id}/${o.at}/${o.status}`,
                  cells: [
                    dateTime(o.at),
                    o.symbol,
                    o.side,
                    o.qty,
                    o.status,
                    o.detail || o.reason,
                  ],
                }))}
              />
            </section>
            <section>
              <h2>Risk and operator actions</h2>
              <Table
                heads={["Time (IST)", "Source", "Change", "Equity"]}
                empty="No risk changes or operator actions recorded."
                rows={[
                  ...(data.risk_events || []).map((r) => ({
                    id: r.at + "/risk",
                    at: r.at,
                    cells: [
                      dateTime(r.at),
                      "Risk policy",
                      `${r.previous} → ${r.state}`,
                      rupees(r.equity),
                    ],
                  })),
                  ...(data.control_events || []).map((r) => ({
                    id: r.at + "/control",
                    at: r.at,
                    cells: [dateTime(r.at), "Operator", r.action, "—"],
                  })),
                ].sort((a, b) => b.at.localeCompare(a.at))}
              />
            </section>
            {data.single_paper && data.book === "paper" ? <SignalLog data={data} token={token} /> : <section>
              <h2>Scheduled reviews</h2>
              <Table
                heads={["Time (IST)", "Result", "Reason"]}
                empty="No completed allocation reviews."
                rows={data.review_events.map((r) => ({
                  id: r.at,
                  cells: [dateTime(r.at), r.status, r.reason],
                }))}
              />
            </section>}
          </>
        )}
        {tab === "Research" && (
          <>
            <StrategyResearch data={data} act={act} busy={busy} />
            {data.archived_books?.length > 0 && <section>
              <h2>Archived paper books</h2>
              <div className="controls">
                {data.archived_books.map(({ name }) => <button key={name} disabled={busy || book === name}
                  onClick={() => {
                    ++version.current;
                    setError("");
                    setBook(name);
                  }}>{bookNames[name]}</button>)}
              </div>
            </section>}
            {data.session_audit && <SessionAudit audit={data.session_audit} />}
            <section>
              <h2>Daily research</h2>
              <ResearchReport report={data.research} />
            </section>
            {data.weekly_research && (
              <section>
                <h2>Weekly independent review</h2>
                <ResearchReport report={data.weekly_research} />
              </section>
            )}
            <section>
              <h2>News and disclosures</h2>
              {news.length ? (
                <ul className="news">
                  {news.map((n) => (
                    <li key={n.id}>
                      <small>
                        {n.source} · {dateTime(n.first_seen)} IST
                      </small>
                      {/^https?:\/\//i.test(n.url) ? (
                        <a href={n.url} target="_blank" rel="noreferrer">
                          {n.title}
                        </a>
                      ) : (
                        n.title
                      )}
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="empty">
                  Waiting for timestamped news and exchange disclosures.
                </p>
              )}
            </section>
          </>
        )}
      </main>
      )}
    </div>
  );
}

const periodDate = new Intl.DateTimeFormat("en-IN", { day: "numeric", month: "short", timeZone: "UTC" });
const shortDate = (day) => periodDate.format(new Date(day + "T00:00:00Z"));
const pnlColor = (amount) => amount > 0 ? "gain" : amount < 0 ? "loss" : "";
const signed = (amount, format) => (amount > 0 ? "+" : "") + format(amount);

function PnlMetric({ label, result }) {
  const { amount, percent, start, end, kind } = result;
  const range = start && (end && end !== start ? `${shortDate(start)}–${shortDate(end)}` : shortDate(start));
  const status = amount == null ? "Awaiting equity"
    : kind === "close" ? "Paper close"
    : kind === "incomplete" ? "Incomplete close" : "Provisional";
  return (
    <article>
      <span>{label}</span>
      <strong className={pnlColor(amount)}>{signed(amount, rupees)}</strong>
      <small>{[range, percent == null ? null : signed(percent, pct), status].filter(Boolean).join(" · ")}</small>
    </article>
  );
}

function PortfolioMetrics({ data }) {
  const { state } = data;
  const { daily, weekly } = periodPnl(data);
  const valuation = data.valuation;
  const finalized = valuation?.official != null && valuation.day === state.last_session;
  const total = (finalized ? valuation.official : state.equity) - state.initial;
  const quoteAt = state.equity_mark?.at || Object.values(state.quote_times || {})
    .filter(time => Number.isFinite(Date.parse(time))).sort((a, b) => Date.parse(a) - Date.parse(b)).at(-1);
  return (
    <div className="metrics">
      <article><span>{valuation ? "Latest quote estimate" : "Portfolio value"}</span>
        <strong>{rupees(state.equity)}</strong>
        {valuation && <small>{quoteAt ? dateTime(quoteAt) + " IST" : "Awaiting quotes"}</small>}
      </article>
      {valuation && <article><span>Official NSE close</span>
        <strong>{rupees(valuation.official)}</strong>
        <small>{valuation.official == null ? "Pending final prices" : valuation.day}</small>
      </article>}
      <article><span>Available cash</span><strong>{rupees(state.cash)}</strong>
        {valuation && <small>Fees {rupees(state.fees)}</small>}
      </article>
      {!valuation && <article><span>Execution fees</span><strong>{rupees(state.fees)}</strong></article>}
      <PnlMetric label="Daily P&L" result={daily} />
      <PnlMetric label="Week-to-date P&L" result={weekly} />
      <article>
        <span>Total P&L</span>
        <strong className={pnlColor(total)}>{signed(total, rupees)}</strong>
        <small>{finalized ? "At the official close" : "Since this book started"}</small>
      </article>
    </div>
  );
}

function PortfolioEquity({ data, daily }) {
  const points = equityHistory(data, daily);
  if (!points.some(({ amount }) => amount != null)) {
    return <p className="empty chart-empty">Waiting for recorded equity for this book.</p>;
  }
  return (
    <EquityChart
      key={`${data.book}/${data.state.strategy_seed_day || ""}/${daily}`}
      points={points}
      daily={daily}
    />
  );
}
