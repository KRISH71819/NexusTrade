import { useEffect, useRef, useState } from "react";
import { ArrowUpRight, CircleStop, KeyRound, Pause, Play, ShieldCheck, Wallet } from "lucide-react";
import { request } from "./api";
import { dateTime, rupees } from "./format";
import "./dhan.css";

const descriptions = {
  kill_on: "Activate kill switch",
  kill_off: "Deactivate kill switch",
  pnl_set: "Set daily P&L exit",
  pnl_stop: "Stop P&L exit",
  pause: "Pause new Dhan buys",
  resume: "Resume real Dhan buys",
};
const states = {
  queued: "Waiting for your private worker. Dhan has not confirmed this change yet.",
  sent: "Request sent. Waiting for Dhan to confirm the new setting.",
  verified: "Verified by reading the current setting back from Dhan.",
  rejected: "The check failed or Dhan declined the request. Review the account at Dhan.",
  expired: "The request expired before it could be sent. Check the connection and try again.",
  unknown: "The outcome is uncertain. Check Dhan before taking another action. No automatic retry.",
};
const validity = {
  automatic: "Automatic renewal on", manual: "Manual renewal", renewal_failed: "Renewal failed",
  expired: "Expired", sign_in: "Sign in again", expiry_unknown: "Expiry unavailable",
};
const label = (status) => ({ active: "Active", inactive: "Inactive" }[status] || "Unconfirmed");
const time = value => value ? dateTime(value) + " IST" : "—";
const inr = value => rupees(Number(value) * 100);
const brokerLink = <a href="https://web.dhan.co/" target="_blank" rel="noreferrer">Open Dhan Web <ArrowUpRight size={14}/></a>;
const regular = "python -m nexus_next.live --registered-ip --remember-token";
const dashboard = "python -m nexus_next.dhan_dashboard --remember-token";
const stopDashboard = "python -m nexus_next.dhan_dashboard --stop";
const istDate = offset => new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Kolkata", day: "2-digit", month: "2-digit", year: "numeric",
}).format(Date.now() + offset * 86400000);

function Connection({ account, connected, reason }) {
  const auth = account?.authorization;
  return <section className="dhan-connection">
    <div className="section-bar">
      <h2><ShieldCheck size={19}/> Real broker account {account?.account_suffix && <span>•••• {account.account_suffix}</span>}</h2>
      <span className={"mode-tag " + (connected ? "dhan-ok" : "")}>{connected ? "Connected" : account?.at ? "Check connection" : "Disconnected"}</span>
    </div>
    <p>{connected ? "Last broker update " + time(account.at) + ". " : reason + " "}
      Main Paper runs independently. These controls affect your real Dhan account even in Paper mode. {brokerLink}</p>
    <dl className="risk-facts">
      <div><dt><KeyRound size={14}/> Dhan Web token</dt><dd>{validity[auth?.state] || "Awaiting worker"}</dd></div>
      <div><dt>Expires</dt><dd>{time(auth?.expires_at)}</dd></div>
      <div><dt>Last renewal</dt><dd>{time(auth?.renewed_at)}</dd></div>
      <div><dt>Token storage</dt><dd>{!auth ? "Private host only" : auth.storage === "windows" ? "Windows Credential Manager" : "In memory"}</dd></div>
    </dl>
    {connected && auth?.state === "automatic" && auth.next_renewal_at &&
      <p>Next renewal around <b>{time(auth.next_renewal_at)}</b>. Keep the private computer awake and connected.</p>}
    {connected && account.account_only && <p className="budget-note"><b>Account controls only.</b> Automatic strategy orders are off. Your private computer handles the Dhan connection.</p>}
    {connected && <p>{account.ip_status === "registered"
      ? "Dhan has a registered IP on file. Verify this computer uses that address before trading."
      : account.ip_status === "missing" ? "Dhan has no registered IP on file. Set one in Dhan Web before trading."
      : "IP registration could not be checked. Verify the address in Dhan Web."}</p>}
    {auth?.storage === "save_failed" && <p role="alert" className="loss">Windows could not save the new token. Keep the worker open and check Credential Manager.</p>}
    {auth?.state === "renewal_failed" && <p role="alert" className="loss">Next renewal attempt {time(auth.retry_at)}. Check open orders in Dhan and sign in again if required.</p>}
    {["expired", "sign_in", "expiry_unknown"].includes(auth?.state) && <p className="budget-note">Generate a fresh token in Dhan Web. For account access in Paper mode, open <b>Reconnect Dhan.cmd</b> in the backend folder on your private computer. Paste the token only at the hidden terminal prompt. For the registered Live worker, use <code>--prompt-token</code>.</p>}
    <details open={!connected || undefined}>
      <summary>Connect Dhan and renew access automatically</summary>
      <ol>
        <li>For balances, account settings and token renewal, open the backend folder on your private Windows computer and run <code className="dhan-command">{dashboard}</code></li>
        <li>If prompted, generate a dedicated token in Dhan Web under Profile → Trading &amp; Data APIs. Enter it at the hidden prompt. Keep it off the website and out of chat. Renewal replaces the original token.</li>
        <li>Leave the computer and worker running. Use the same command after a restart. An expired or revoked token requires a fresh sign-in.</li>
      </ol>
      <p>To disconnect the dashboard worker, run <code className="dhan-command">{stopDashboard}</code></p>
      <p>For automatic real orders, first stop the dashboard worker and check the saved mode in <a href="#portfolio">Portfolio</a>. Only on the computer whose static IP you registered with Dhan, run <code className="dhan-command">{regular}</code>
        Check the account and confirm the real cash limit in Portfolio. Keep the worker and website on the same software version.</p>
    </details>
  </section>;
}

function Review({ draft, changed, close, confirm, busy }) {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    el.showModal();
    return () => el.close();
  }, []);
  const {action, settings, suffix, scope} = draft;
  return <dialog className="dhan-review" ref={ref} aria-labelledby="dhan-review-title" onCancel={e => { e.preventDefault(); close(); }}>
    <span className="mode-tag live-tag">Real Dhan account · •••• {suffix}</span>
    <h2 id="dhan-review-title">{descriptions[action]}</h2>
    {action === "kill_on" && <p>NexusTrade will return to Paper immediately and ask Dhan to block trading across your account for the day. This does not sell positions or cancel unrelated orders. Verify the result at Dhan.</p>}
    {action === "kill_off" && <p>This asks Dhan to allow trading again on this account. Dhan may keep the block in place. NexusTrade stays in Paper.</p>}
    {action === "pnl_set" && <p>Dhan may place real market orders for all eligible intraday positions today at {inr(settings.profit_inr)} profit or {inr(settings.loss_inr)} loss.
      Actual results may differ. {settings.enable_kill ? "Dhan will also be asked to activate the kill switch." : "The kill switch is not requested."}</p>}
    {action === "pnl_stop" && <p>This removes the current broker exit for {scope}. Existing positions and orders may remain open.</p>}
    {action === "pause" && <p>NexusTrade will stop new Dhan buys and request cancellation of its pending buys when connected. It continues managing protective exits. Already submitted orders can still fill.</p>}
    {action === "resume" && <p>The strategy can immediately submit real buy orders within the existing cash limit of {rupees(draft.cap)}.</p>}
    {changed && <p role="alert" className="loss">The account or settings changed. Close and review them again.</p>}
    <div className="controls">
      <button type="button" onClick={close} autoFocus>Cancel</button>
      <button type="button" disabled={changed || busy} className="live-confirm" onClick={confirm}>Confirm {descriptions[action].toLowerCase()}</button>
    </div>
  </dialog>;
}

function TradingControls({ data, act, busy }) {
  const {account, panel = {}} = data.live;
  const connected = !!panel.connected;
  const kill = account?.controls?.kill, pnl = account?.controls?.pnl;
  const [profit, setProfit] = useState("");
  const [loss, setLoss] = useState("");
  const [lock, setLock] = useState(false);
  const [draft, setDraft] = useState(null);
  const [problem, setProblem] = useState("");
  const live = data.mode === "live";
  const flat = account?.open_positions === 0 && account?.open_orders === 0 && account?.unresolved === 0
    && !Object.keys(account?.positions || {}).length;
  const scope = pnl?.products?.join(", ") || "Dhan positions";
  const valid = [profit, loss].every(n => /^\d+$/.test(n) && +n > 0 && +n <= 1000000000);
  const available = !panel.pending && connected;
  const can = {
    kill_on: available && ["inactive", "unreported"].includes(kill) && flat,
    kill_off: available && kill === "active" && !live,
    pnl_set: available && kill === "inactive" && pnl?.status === "inactive" && !live && valid,
    pnl_stop: available && pnl?.status === "active" && !live,
    pause: live && !!panel.account_key && !panel.buys_paused,
    resume: live && panel.buys_paused && data.live.enabled && connected && account?.risk === "normal",
  };
  function review(action) {
    if (!can[action] || busy) return;
    setProblem("");
    setDraft({action, scope, suffix: account?.account_suffix || "Live", epoch: panel.epoch, cap: data.live.cap,
      revision: panel.pause_revision, expected: panel.expected, account_key: live ? panel.account_key : account.account_key,
      settings: action === "pnl_set" ? {profit_inr: +profit, loss_inr: +loss, enable_kill: lock} : null});
  }
  const changed = draft && (!can[draft.action] || draft.expected !== panel.expected ||
    draft.epoch !== panel.epoch || draft.revision !== panel.pause_revision ||
    draft.account_key !== (live ? panel.account_key : account?.account_key));
  async function confirm() {
    if (changed || busy) return;
    const {account_key, epoch, action, settings, expected, revision} = draft;
    const common = {account_key, epoch, confirm_real_account: true};
    setDraft(null);
    const entries = action === "pause" || action === "resume";
    const accepted = entries
      ? await act("/api/dhan/entries", {...common, paused: action === "pause", revision})
      : await act("/api/dhan/control", {...common, action, settings, expected});
    if (!accepted) setProblem("Request unconfirmed. Check your real account at Dhan before trying again.");
    else if (!entries) {setProfit(""); setLoss(""); setLock(false);}
  }
  const command = panel.command;
  const toggle = kill === "active" ? "kill_off" : "kill_on";
  const pause = panel.buys_paused ? "resume" : "pause";
  return <>
    {draft && <Review draft={draft} busy={busy} changed={changed} confirm={confirm} close={() => setDraft(null)}/>}
    {problem && <p className="budget-note" role="alert">{problem}</p>}
    {command && <div role="status" className={"notice dhan-receipt " + command.state}>
      <b>{descriptions[command.action]} · {time(command.updated || command.requested)}</b> {states[command.state]}
    </div>}
    {live && <div className="dhan-pause">
      <div><b>{panel.buys_paused ? "New Dhan buys paused" : "Automatic buying enabled"}</b>
        <p>Pausing leaves protective exits running. Check pending orders and fills directly at Dhan.</p></div>
      <button disabled={busy || !can[pause]} onClick={() => review(pause)}>
        {panel.buys_paused ? <Play size={16}/> : <Pause size={16}/>} {descriptions[pause]}</button>
    </div>}
    <div className="dhan-grid">
      <section className="dhan-control">
        <div className="section-bar"><h2><CircleStop size={19}/> Kill switch</h2>
          <span className={kill === "active" && connected ? "mode-tag live-tag" : "mode-tag"}>{connected ? label(kill) : "Unconfirmed"}</span></div>
        <p>Stops trading across the Dhan account for the day. Dhan requires no open positions or pending orders before activation.</p>
        <dl className="dhan-numbers">
          <div><dt>Open positions</dt><dd>{connected ? account.open_positions ?? "—" : "—"}</dd></div>
          <div><dt>Pending orders</dt><dd>{connected ? account.open_orders ?? "—" : "—"}</dd></div>
        </dl>
        {!connected ? <p>Connect your worker to see the current setting. For urgent action, use Dhan Web directly.</p> :
          kill === "active" ? <p>Removing the block requires Dhan approval. NexusTrade stays in Paper.</p> :
          kill === "unreported" && flat ? <p className="budget-note">Dhan returned a blank status. You can request a block. Check Dhan Web until activation is confirmed. Live stays off.</p> :
          kill !== "inactive" ? <p className="budget-note">Dhan did not confirm the switch status. Check it in Dhan Web. Live activation stays blocked.</p> :
          !flat ? <p className="budget-note">Review outstanding positions and orders at Dhan first. This switch does not liquidate holdings.</p> :
          <p>Activation also disarms Live in NexusTrade. A broker reset cannot restart Live.</p>}
        <div className="controls">
          <button className="live-confirm" disabled={busy || !can[toggle]} onClick={() => review(toggle)}>{descriptions[toggle]}</button>
          {brokerLink}
        </div>
      </section>
      <section className="dhan-control">
        <div className="section-bar"><h2>Daily P&amp;L exit</h2>
          <span className="mode-tag">{connected ? label(pnl?.status) : "Unconfirmed"}</span></div>
        <p>Dhan can exit all eligible intraday positions at market prices for the day. NexusTrade uses CNC delivery orders. Keep its protective exits running separately.</p>
        {live && <p className="budget-note">Return to Paper to edit account-wide exit settings.</p>}
        {connected && !live && kill !== "inactive" && pnl?.status === "inactive" &&
          <p className="budget-note">Daily exit setup requires Dhan to confirm the kill switch is inactive.</p>}
        {connected && pnl?.status === "active" ? <>
          <p>{scope} · Profit {rupees(pnl.profit)} · Loss {rupees(pnl.loss)} · Kill switch {pnl.kill ? "requested" : "off"}</p>
          <div className="controls"><button className="live-confirm" disabled={busy || !can.pnl_stop} onClick={() => review("pnl_stop")}>Stop P&amp;L exit</button></div>
        </> : <form onSubmit={event => {event.preventDefault(); review("pnl_set");}}>
          <fieldset disabled={busy || live || !available || kill !== "inactive" || pnl?.status !== "inactive"}>
            <div className="dhan-fields">
              <label>Profit target (₹)<input type="number" min="1" max="1000000000" required value={profit} onChange={e => setProfit(e.target.value)}/></label>
              <label>Maximum loss (₹)<input type="number" min="1" max="1000000000" required value={loss} onChange={e => setLoss(e.target.value)}/></label>
            </div>
            <label className="dhan-check"><input type="checkbox" checked={lock} onChange={e => setLock(e.target.checked)}/> Ask Dhan to activate the kill switch after exit</label>
            <button disabled={busy || !can.pnl_set}>Review P&amp;L exit</button>
          </fieldset>
        </form>}
      </section>
    </div>
  </>;
}

const columns = {
  positions: [["Symbol","symbol"],["Product","product"],["Net shares","qty"],["Realized","realized",rupees],["Unrealized","unrealized",rupees]],
  holdings: [["Symbol","symbol"],["Total","total"],["Available","available"],["Average cost","avg",rupees],["Last price","last",rupees]],
  orders: [["Updated","time"],["Symbol","symbol"],["Product","product"],["Side","side"],["Quantity","qty"],["Filled","filled"],["Price","price",rupees],["Status","status"]],
  trades: [["Time","time"],["Symbol","symbol"],["Product","product"],["Side","side"],["Quantity","qty"],["Price","price",rupees]],
  ledger: [["Date","day"],["Type","type"],["Credit","credit",rupees],["Debit","debit",rupees],["Balance","balance",rupees]],
};
columns.history = [...columns.trades, ["Reported charges","charges",rupees]];

function BrokerTable({ title, type, rows = [], count = rows.length }) {
  return <details className="dhan-rows">
    <summary>{title} · {count} {count > rows.length && "(showing " + rows.length + ")"}</summary>
    {rows.length ? <div className="table-scroll">
      <table><thead><tr>{columns[type].map(([name]) => <th key={name}>{name}</th>)}</tr></thead>
      <tbody>{rows.map((row, i) => <tr key={i}>{columns[type].map(([name, key, format]) =>
        <td key={name}>{format ? format(row[key]) : row[key] ?? "—"}</td>)}</tr>)}</tbody></table>
    </div> : <p>No records for this period.</p>}
  </details>;
}

function Statements({ token, connected, accountKey }) {
  const [start, setStart] = useState(() => istDate(-6));
  const [end, setEnd] = useState(() => istDate(0));
  const [report, setReport] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const waiting = report?.state === "queued";
  useEffect(() => {
    if (!accountKey || loading || (report && !waiting)) return;
    let cancelled = false, timer;
    async function read() {
      try {
        const reply = await request("/api/dhan/statements", token);
        if (cancelled) return;
        setError("");
        const value = reply.report?.account_key === accountKey ? reply.report : null;
        setReport(value);
        if (value?.state === "queued") timer = setTimeout(read, 5000);
      } catch (e) {
        if (!cancelled) setError(e.message);
      }
    }
    read();
    return () => {cancelled = true; clearTimeout(timer);};
  }, [accountKey, token, loading, waiting, report?.at]);
  async function load(page) {
    if (loading || !connected) return;
    try {
      setLoading(true); setError("");
      const requestData = {account_key: accountKey, start, end, page};
      setReport(await request("/api/dhan/statements", token, {method: "POST", body: JSON.stringify(requestData)}));
    } catch (e) {setError(e.message);}
    finally {setLoading(false);}
  }
  const locked = !connected || loading || (waiting && !error);
  return <section>
    <h2>Past trades and ledger</h2>
    <p>Choose up to 31 calendar days. Only the latest requested statement is shown here.</p>
    <form className="dhan-fields" onSubmit={e => { e.preventDefault(); load(0); }}>
      <label>From<input aria-label="Statement start" type="date" required max={end} value={start} onChange={e=> setStart(e.target.value)}/></label>
      <label>To<input aria-label="Statement end" type="date" required min={start} max={istDate(0)} value={end} onChange={e=> setEnd(e.target.value)}/></label>
      <button disabled={locked}>Fetch statement</button>
    </form>
    {error && <p role="alert" className="loss">{error}</p>}
    {waiting && !error && <p role="status">Waiting for Dhan to return the statement…</p>}
    {["unavailable","expired"].includes(report?.state) && <p className="budget-note">Statement unavailable. Check the connection and dates before trying again.</p>}
    {report?.state === "ready" && <>
      <p>{report.start} to {report.end} · Trade page {report.page + 1} · Requested {time(report.at)}</p>
      <BrokerTable title="Past trades" type="history" rows={report.trades} count={report.trade_count}/>
      <div className="controls">
        <button disabled={locked || !report.page || start !== report.start || end !== report.end} onClick={()=>load(report.page - 1)}>Previous trades</button>
        <button disabled={locked || !report.trade_count || start !== report.start || end !== report.end} onClick={()=>load(report.page + 1)}>Next trades</button>
      </div>
      <BrokerTable title="Ledger" type="ledger" rows={report.ledger} count={report.ledger_count}/>
    </>}
  </section>;
}

export default function Dhan({ data, act, busy, token }) {
  const {account, reason, panel = {}} = data.live;
  const details = account?.details;
  return <div className="dhan">
    <Connection account={account} connected={panel.connected} reason={reason}/>
    <TradingControls data={data} act={act} busy={busy}/>
    <section>
      <div className="section-bar"><h2><Wallet size={18}/> Funds and account activity</h2><span>{time(account?.at)}</span></div>
      {!panel.connected && <p>{details ? "Last reported balances may be out of date." : "Connect the registered worker to view balances, orders, holdings, positions and fills."}</p>}
      <dl className="risk-facts">
        {[["Available balance", details?.funds?.available], ["Withdrawable", details?.funds?.withdrawable],
          ["Margin used", details?.funds?.used], ["Collateral", details?.funds?.collateral]].map(([name,value]) =>
          <div key={name}><dt>{name}</dt><dd>{rupees(value)}</dd></div>)}
      </dl>
      {details && <>
        <p>Cash available to the strategy {rupees(account.cash)} · Broker data includes trades placed outside NexusTrade.</p>
        {Object.entries({positions:"Positions",holdings:"Holdings",orders:"Today’s orders",trades:"Today’s fills"}).map(([key,title]) =>
          <BrokerTable key={key} title={title} type={key} rows={details[key]} count={details.counts[key]}/>)}
      </>}
    </section>
    <Statements key={account?.account_key} connected={panel.connected} accountKey={account?.account_key} token={token}/>
  </div>;
}
