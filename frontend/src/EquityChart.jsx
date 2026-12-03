import { useEffect, useRef } from "react";
import { createChart, ColorType } from "lightweight-charts";

const inr = Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 });

export default function EquityChart({ points }) {
  const container = useRef(null);
  const series = useRef(null);
  const chart = useRef(null);
  const firstDraw = useRef(true);
  useEffect(() => {
    if (!container.current) return;
    const el = container.current;
    const instance = createChart(el, {
      width: el.clientWidth,
      height: 230,
      layout: {
        background: { type: ColorType.Solid, color: "#101722" },
        textColor: "#a3b1c6",
        fontFamily: "Consolas, monospace",
      },
      grid: { vertLines: { visible: false }, horzLines: { color: "#253246" } },
      rightPriceScale: { borderVisible: false },
      timeScale: {
        timeVisible: true,
        minimumHeight: 32,
        secondsVisible: false,
        borderColor: "#253246",
        tickMarkFormatter: (ts) =>
          new Date(Number(ts) * 1000).toLocaleString("en-IN", {
            timeZone: "Asia/Kolkata",
            day: "2-digit",
            month: "short",
            hour: "2-digit",
            minute: "2-digit",
          }),
      },
      localization: {
        priceFormatter: (x) => "₹" + inr.format(x),
        timeFormatter: (ts) =>
          new Date(Number(ts) * 1000).toLocaleString("en-IN", {
            timeZone: "Asia/Kolkata",
          }),
      },
    });
    const line = instance.addAreaSeries({
      lineColor: "#79aaff",
      topColor: "rgba(121,170,255,.24)",
      bottomColor: "rgba(121,170,255,.01)",
      lineWidth: 2,
      priceLineVisible: false,
    });
    series.current = line;
    chart.current = instance;
    const observer = new ResizeObserver(() =>
      instance.applyOptions({ width: el.clientWidth }),
    );
    observer.observe(el);
    return () => {
      observer.disconnect();
      instance.remove();
      series.current = null;
      chart.current = null;
      firstDraw.current = true;
    };
  }, []);
  useEffect(() => {
    if (!series.current) return;
    const data = new Map(
      points.map((p) => [Math.floor(Date.parse(p.at) / 1000), p.equity / 100]),
    );
    series.current.setData(
      Array.from(data, ([time, value]) => ({ time, value })).sort(
        (a, b) => a.time - b.time,
      ),
    );
    if (firstDraw.current && data.size) {
      chart.current.timeScale().fitContent();
      firstDraw.current = false;
    }
  }, [points]);
  return (
    <div
      ref={container}
      role="img"
      aria-label="Portfolio equity in rupees over time"
    />
  );
}
