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
        background: { type: ColorType.Solid, color: "#ffffff" },
        textColor: "#586963",
        fontFamily: "Inter, sans-serif",
      },
      grid: { vertLines: { visible: false }, horzLines: { color: "#e8eeea" } },
      rightPriceScale: { borderVisible: false },
      timeScale: {
        timeVisible: true,
        minimumHeight: 32,
        secondsVisible: false,
        borderColor: "#dce5df",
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
      lineColor: "#167859",
      topColor: "rgba(44,154,111,.28)",
      bottomColor: "rgba(44,154,111,.01)",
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
