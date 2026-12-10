import { useEffect, useRef, useState } from "react";
import { createChart, CrosshairMode } from "lightweight-charts";
import { rupees, dateTime } from "./format";

const up = "#38c7a0";
const down = "#f17685";
const volumeLabel = new Intl.NumberFormat("en-IN", { notation: "compact", maximumFractionDigits: 2 });
const toClock = (seconds) => dateTime(new Date(seconds * 1000));

function average(bars, period) {
  let sum = 0;
  return bars.flatMap(({ close, time }, index) => {
    sum += close;
    if (index >= period) sum -= bars[index - period].close;
    return index >= period - 1 ? [{ time, value: sum / period }] : [];
  });
}

function chartMarkers(fills, signals, bars, interval) {
  const times = new Set(bars.map(({ time }) => time));
  const days = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Kolkata", dateStyle: "short" });
  const bucket = interval === "5m" ? 300 : 900;
  const orders = [...fills, ...signals.map((signal) => ({
    at: signal.candle_at, side: "signal", status: signal.status,
  }))];
  return orders.flatMap((fill) => {
    const stamp = new Date(fill.at);
    const time = interval === "1D"
      ? days.format(stamp)
      : Math.floor(stamp.valueOf() / (bucket * 1000)) * bucket;
    if (!times.has(time)) return [];
    const buy = fill.side.toLowerCase() === "buy";
    if (fill.side === "signal") return [{
      time, position: "belowBar", color: "#eebd65", shape: "circle",
      text: { skipped: "Skipped signal", observed: "Observed signal" }[fill.status] || "Buy signal",
    }];
    return [{
      time, position: buy ? "belowBar" : "aboveBar", color: buy ? up : down,
      shape: buy ? "arrowUp" : "arrowDown", text: `${buy ? "B" : "S"} ${fill.qty}`,
    }];
  }).sort((a, b) => a.time < b.time ? -1 : a.time > b.time ? 1 : 0);
}

export default function MarketChart({ bars, fills, signals = [], interval, overlays, symbol, range }) {
  const node = useRef(null);
  const chart = useRef(null);
  const fit = useRef("");
  const [hovered, setHovered] = useState(null);
  const displayed = bars.find((b) => b.time === hovered) ?? bars.at(-1);

  useEffect(() => {
    const element = node.current;
    const instance = createChart(element, {
      autoSize: true,
      layout: { background: { color: "#101722" }, textColor: "#a3b1c6", fontFamily: "Consolas, monospace" },
      grid: { vertLines: { color: "#1c2839" }, horzLines: { color: "#1c2839" } },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: "#637896", labelBackgroundColor: "#283750" },
        horzLine: { color: "#637896", labelBackgroundColor: "#283750" },
      },
      rightPriceScale: { borderColor: "#25344a", scaleMargins: { top: 0.12, bottom: 0.24 }, minimumWidth: 62 },
      timeScale: {
        timeVisible: interval !== "1D", secondsVisible: false, borderColor: "#25344a", rightOffset: 3, minimumHeight: 30,
        ...(interval !== "1D" && {
          tickMarkFormatter: (time, type) => new Intl.DateTimeFormat("en-IN", {
            timeZone: "Asia/Kolkata",
            ...(type >= 3 ? { hour: "2-digit", minute: "2-digit" } : { day: "numeric", month: "short" }),
          }).format(new Date(time * 1000)),
        }),
      },
      handleScroll: { vertTouchDrag: false },
      localization: {
        locale: "en-IN",
        priceFormatter: (value) => rupees(value * 100),
        ...(interval !== "1D" && { timeFormatter: toClock }),
      },
    });
    const candles = instance.addCandlestickSeries({ upColor: up, downColor: down, wickUpColor: up, wickDownColor: down, borderVisible: false });
    const volume = instance.addHistogramSeries({ priceScaleId: "", priceFormat: { type: "volume" }, lastValueVisible: false, priceLineVisible: false });
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.80, bottom: 0 } });
    const lines = [instance.addLineSeries({ color: "#eebd65", lineWidth: 1, lastValueVisible: false, priceLineVisible: false }),
      instance.addLineSeries({ color: "#80aaff", lineWidth: 1, lastValueVisible: false, priceLineVisible: false })];
    instance.subscribeCrosshairMove(({ seriesData }) => setHovered(seriesData.get(candles)?.time ?? null));
    chart.current = { instance, candles, volume, lines };
    return () => {
      instance.remove();
      chart.current = null;
      fit.current = "";
    };
  }, [interval]);

  useEffect(() => {
    const { instance, candles, volume, lines } = chart.current;
    candles.setData(bars);
    candles.setMarkers(chartMarkers(fills, signals, bars, interval));
    volume.setData(bars.map((b) => ({
      time: b.time, value: b.volume, color: b.close >= b.open ? "#256350" : "#723b4c",
    })));
    lines[0].setData(overlays ? average(bars, 20) : []);
    lines[1].setData(overlays ? average(bars, 50) : []);
    const view = `${symbol}/${interval}/${range}`;
    if (fit.current !== view) {
      const count = interval === "1D" ? range : 50;
      instance.timeScale().setVisibleLogicalRange({ from: Math.max(-1, bars.length - count), to: bars.length + 2 });
      fit.current = view;
    }
  }, [bars, fills, signals, interval, overlays, range, symbol]);

  return (
    <>
      <div className="chart-ohlc">
        <strong>{typeof displayed.time === "number" ? `${toClock(displayed.time)} IST` : displayed.time}</strong>
        {["open", "high", "low", "close"].map((key) => (
          <span key={key}>{key[0].toUpperCase()} <b>{rupees(displayed[key] * 100)}</b></span>
        ))}
        <span>Vol <b>{volumeLabel.format(displayed.volume)}</b></span>
      </div>
      <div className="market-canvas" ref={node} role="img" aria-label={`${symbol} ${interval} candlesticks, volume and paper fill markers`} />
    </>
  );
}
