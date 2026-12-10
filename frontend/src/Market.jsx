import { useEffect, useMemo, useState } from "react";
import { Activity, ArrowUpRight, CandlestickChart, RefreshCw, Search, Star } from "lucide-react";
import MarketChart from "./MarketChart";
import { request } from "./api";
import { dateTime, pct, rupees } from "./format";

const benchmark = { key: "NSE_INDEX|Nifty 500", symbol: "NIFTY 500", name: "Nifty 500 Index" };
const starters = ["RELIANCE", "HDFCBANK", "TCS", "INFY", "SBIN", "ICICIBANK", "ITC", "LT"];
const storageKey = "nexus.market.watchlist";
const emptyBars = [];
const ranges = [[22, "1M"], [65, "3M"], [130, "6M"], [265, "1Y"]];
const compactVolume = new Intl.NumberFormat("en-IN", { notation: "compact", maximumFractionDigits: 2 });

function watchlist() {
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey));
    return Array.isArray(saved) ? saved.filter((key) => typeof key === "string") : starters;
  } catch {
    return starters;
  }
}

function Details({ rows }) {
  return <dl className="market-details">{rows.map(([label, value, id]) => (
    <div key={id ?? label}><dt>{label}</dt><dd>{value ?? "—"}</dd></div>
  ))}</dl>;
}

function PriceHistory({ bars }) {
  const latest = bars.at(-1);
  if (!latest) return null;
  const cutoff = new Date(latest.time);
  cutoff.setUTCDate(cutoff.getUTCDate() - 364);
  const since = cutoff.toISOString().slice(0, 10);
  const year = bars[0].time <= since ? bars.filter((bar) => bar.time >= since) : [];
  const last20 = bars.slice(-20);
  const avgVol = last20.reduce((sum, bar) => sum + bar.volume, 0) / last20.length;
  const rows = [];
  if (year.length) {
    const high = Math.max(...year.map((bar) => bar.high));
    const low = Math.min(...year.map((bar) => bar.low));
    rows.push(["52-week high", rupees(high * 100)], ["52-week low", rupees(low * 100)]);
  }
  if (last20.length === 20 && avgVol > 0) rows.push(["20-session avg. volume", compactVolume.format(avgVol)]);
  if (!rows.length) return null;
  return <div className="stock-block"><h3>Price statistics</h3><Details rows={rows} /></div>;
}

function Prices({ bars }) {
  const end = bars.at(-1);
  const prior = bars.at(-2);
  const delta = prior ? (end.close / prior.close - 1) * 100 : null;
  return (
    <div className="market-price">
      <strong>{rupees(end?.close == null ? null : end.close * 100)}</strong>
      {delta != null && <span className={delta < 0 ? "loss" : "gain"}>{delta >= 0 ? "+" : ""}{pct(delta)}</span>}
      {end && <small>vs previous candle</small>}
    </div>
  );
}

export function marketHref(key) {
  return "#market?stock=" + encodeURIComponent(key);
}

export default function Market({ data, token, selectedKey, news }) {
  const requestedKey = selectedKey?.trim() || "";
  const validKey = requestedKey === benchmark.key || /^NSE_EQ\|[A-Z0-9]{12}$/.test(requestedKey);
  const key = validKey ? requestedKey : benchmark.key;
  const invalidLink = Boolean(requestedKey) && !validKey;
  const [directory, setDirectory] = useState(null);
  const [directoryRetry, retryDirectory] = useState(0);
  const [directoryError, setDirectoryError] = useState("");
  const [prices, setPrices] = useState(null);
  const [interval, setChartInterval] = useState("1D");
  const [range, setRange] = useState(65);
  const [overlays, setOverlays] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [list, setList] = useState("Watchlist");
  const [query, setQuery] = useState("");
  const [pinned, setPinned] = useState(watchlist);
  const opens = data.health.session?.opens;
  const closes = data.health.session?.closes;
  const normalized = query.trim().toUpperCase();
  const positions = data.state.positions;
  const ranks = data.state.ranks;
  const quoteTimes = data.state.quote_times;
  const selectedRank = ranks.find((row) => row.member.key === key);
  const position = positions[key];
  const articles = news.filter((item) => item.instrument === key);
  const fills = useMemo(() => data.fills.filter((fill) => fill.key === key), [data.fills, key]);
  const signals = useMemo(() => (data.signals || []).filter((signal) => signal.key === key), [data.signals, key]);
  const rankByKey = useMemo(() => new Map(ranks.map((row) => [row.member.key, row.rank])), [ranks]);

  useEffect(() => {
    const abort = new AbortController();
    const params = new URLSearchParams({ key, interval });
    request(`/api/market/chart?${params}`, token, { signal: abort.signal })
      .then((result) => setPrices({ key, interval, refresh, result }))
      .catch((error) => {
        if (!abort.signal.aborted) {
          const message = error.status === 422
            ? "This chart request was rejected. Try again or choose a symbol."
            : error.message;
          setPrices({ key, interval, refresh, error: message });
        }
      });
    return () => abort.abort();
  }, [interval, key, refresh, token]);

  useEffect(() => {
    if (!opens || !closes) return;
    const timer = window.setInterval(() => {
      const now = Date.now();
      if (!document.hidden && now >= Date.parse(opens) && now <= Date.parse(closes) + 300_000) {
        setRefresh((value) => value + 1);
      }
    }, 45_000);
    return () => window.clearInterval(timer);
  }, [opens, closes]);

  useEffect(() => {
    const abort = new AbortController();
    request("/api/market/instruments", token, { signal: abort.signal })
      .then((result) => { setDirectory(result); setDirectoryError(""); })
      .catch((error) => { if (!abort.signal.aborted) setDirectoryError(error.message); });
    return () => abort.abort();
  }, [token, directoryRetry]);

  const response = prices?.key === key && prices.interval === interval ? prices : null;
  const current = response?.result;
  const busy = response?.refresh !== refresh;
  const bars = current?.bars || emptyBars;
  const lastBar = bars.at(-1)?.time;
  const available = directory?.instruments || [benchmark];
  const selected = current?.instrument ?? available.find((item) => item.key === key) ?? selectedRank?.member ?? { symbol: position?.symbol || "Stock" };
  const isPinned = pinned.includes(key) || pinned.includes(selected.symbol);
  let items = normalized
    ? available.filter(({ symbol, name }) => symbol.toUpperCase().includes(normalized) || name.toUpperCase().includes(normalized))
    : list === "Ranked"
      ? ranks.map(({ member }) => ({ ...member, name: member.sector }))
      : list === "Holdings"
        ? Object.entries(positions).map(([key, p]) => ({ key, symbol: p.symbol, name: "Paper holding" }))
        : available.filter((item) => item.key === benchmark.key || pinned.includes(item.key) || pinned.includes(item.symbol));
  if (normalized) items = items.sort((a, b) => Number(b.symbol === normalized) - Number(a.symbol === normalized) || a.symbol.localeCompare(b.symbol));

  function pin() {
    const next = isPinned ? pinned.filter((item) => item !== key && item !== selected.symbol) : [...pinned, key];
    setPinned(next);
    try { localStorage.setItem(storageKey, JSON.stringify(next)); } catch {}
  }

  return (
    <div className="trading-desk">
      <section className="symbol-pane" aria-label="Symbol browser">
        <div className="desk-heading"><h2>Symbols</h2><span>NSE</span></div>
        <label className="symbol-search">
          <Search size={16} />
          <input type="search" placeholder="Search symbol or company" aria-label="Search symbol or company" value={query} onChange={(e) => setQuery(e.target.value)} />
        </label>
        {(directoryError || directory?.status === "unavailable" || directory?.status === "stale") && (
          <p className="symbol-status">NSE directory {directory?.status === "stale" ? "may be stale" : "unavailable"}. <button onClick={() => retryDirectory(directoryRetry + 1)}>Retry</button></p>
        )}
        <div className="symbol-tabs" aria-label="Symbol lists">
          {["Watchlist", "Ranked", "Holdings"].map((name) => <button key={name} aria-pressed={!normalized && list === name} onClick={() => { setList(name); setQuery(""); }}>{name}</button>)}
        </div>
        <div className="symbol-list">
          {items.slice(0, 80).map((item) => (
            <a key={item.key} href={marketHref(item.key)} aria-current={item.key === key ? "true" : undefined}>
              <span><strong>{item.symbol}</strong><small>{item.name}</small></span>
              {rankByKey.has(item.key) && <span className="symbol-rank">#{rankByKey.get(item.key)}</span>}
            </a>
          ))}
          {!items.length && <p className="empty">{normalized ? "No matching symbols." : list === "Ranked" ? "Waiting for the next ranking snapshot." : "No stocks in this list."}</p>}
          {items.length > 80 && <p className="empty">Showing the first 80. Search to narrow the list.</p>}
        </div>
      </section>

      <section className="price-pane" aria-label="Price chart">
        <div className="price-heading">
          <div>
            <div className="market-symbol"><CandlestickChart size={20} /><h2>{selected.symbol}</h2>{key !== benchmark.key && <button aria-label={isPinned ? "Remove from watchlist" : "Add to watchlist"} aria-pressed={isPinned} onClick={pin}><Star size={17} fill={isPinned ? "currentColor" : "none"} /></button>}</div>
            <p>{selected.name || "NSE equity"}</p>
            <Prices bars={bars} />
          </div>
          <button className="icon-btn" aria-label="Refresh prices" title="Refresh prices" disabled={busy} onClick={() => setRefresh(refresh + 1)}><RefreshCw size={16} /></button>
        </div>
        <div className="chart-toolbar">
          <div className="seg" aria-label="Candle interval">
            {["5m", "15m", "1D"].map((value) => <button key={value} aria-pressed={interval === value} onClick={() => setChartInterval(value)}>{value}</button>)}
          </div>
          {interval === "1D" && <div className="seg market-ranges" aria-label="Chart range">
            {ranges.map(([value, label]) => <button key={value} aria-pressed={range === value} onClick={() => setRange(value)}>{label}</button>)}
          </div>}
          <button className="overlay-toggle" aria-pressed={overlays} onClick={() => setOverlays(!overlays)}>SMA 20 / 50</button>
        </div>
        {invalidLink && <p className="symbol-status" role="status">This stock link is invalid. Showing NIFTY 500.</p>}
        {bars.length > 0
          ? <MarketChart key={`${key}/${interval}`} bars={bars} fills={fills} signals={signals} interval={interval} overlays={overlays} symbol={selected.symbol} range={range} />
          : <div className="market-chart-state" role="status">
              <Activity size={26} />
              {busy ? "Loading Upstox candles…" : response?.error || "No candles returned for this interval."}
              {!busy && <button onClick={() => setRefresh(refresh + 1)}>Try again</button>}
            </div>}
        <footer className="chart-footer">
          <span>Upstox · {interval === "1D" ? "Daily bars" : `${parseInt(interval, 10)}-minute bars · IST`}
            {lastBar != null && ` · Latest ${typeof lastBar === "number" ? dateTime(new Date(lastBar * 1000)) : lastBar}`}
            {current?.current_intraday === "provisional" && " · Current session provisional"}
            {current?.current_intraday === "unavailable" && " · Current session unavailable"}
            {busy && bars.length > 0 && " · Refreshing"}
          </span>
          {overlays && <span><i className="sma20" /> SMA 20 <i className="sma50" /> SMA 50</span>}
        </footer>
      </section>

      <section className="stock-pane" aria-label="Instrument details">
        <div className="desk-heading"><h2>Instrument</h2><span>{key === benchmark.key ? "Index" : "Cash equity"}</span></div>
        {interval === "1D" && <PriceHistory bars={bars} />}
        <div className="stock-block">
          <h3>Strategy snapshot</h3>
          {selectedRank ? <Details rows={[
            ["Sector", selectedRank.member.sector],
            ["Momentum rank", `#${selectedRank.rank} / ${ranks.length}`],
            ["Momentum score", selectedRank.score.toFixed(3)],
            ["6-month return", pct(selectedRank.six * 100)],
            ["12-month return", pct(selectedRank.twelve * 100)],
            ["Annualized volatility", pct(selectedRank.volatility * 100)],
            ["Median daily traded value", rupees(selectedRank.daily_value * 100)],
          ]} /> : <p>{key === benchmark.key ? "Benchmark for the momentum strategy." : "This stock has no rank in the current strategy snapshot."}</p>}
          {key !== benchmark.key && <a className="detail-link" href={"#rankings?stock=" + encodeURIComponent(key)}>Allocation evidence <ArrowUpRight size={14} /></a>}
        </div>
        <div className="stock-block">
          <h3>Paper position</h3>
          {position ? <Details rows={[
            ["Shares", position.qty],
            ["Last mark", rupees(position.mark)],
            ["Market value", rupees(position.qty * position.mark)],
            ["Net unrealized P&L", rupees(position.qty * position.mark - position.cost)],
            ["Mark time (IST)", dateTime(quoteTimes[key])],
          ]} /> : <p>No shares held in this book.</p>}
        </div>
        {fills.length > 0 && <div className="stock-block"><h3>Recent paper fills</h3><Details rows={fills.slice(0, 4).map((fill) => [
          `${dateTime(fill.at)} · ${fill.side.toUpperCase()}`, `${fill.qty} @ ${rupees(fill.price)}`, fill.id,
        ])} /></div>}
        <div className="stock-block">
          <h3>Headlines</h3>
          {articles.length ? <ul className="news">{articles.slice(0, 4).map((item) => (
            <li key={item.id}><small>{item.source} · {dateTime(item.first_seen)} IST</small>{/^https?:\/\//i.test(item.url)
              ? <a href={item.url} target="_blank" rel="noreferrer">{item.title}</a> : item.title}</li>
          ))}</ul> : <p>No tagged headlines in the latest journal update.</p>}
          <a className="detail-link" href="#research">All news <ArrowUpRight size={14} /></a>
        </div>
      </section>
    </div>
  );
}
