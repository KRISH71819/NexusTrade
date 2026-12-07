import { useEffect, useRef, useState } from "react";
import { createChart, ColorType, TickMarkType } from "lightweight-charts";
import { dateTime, rupees } from "./format";

const dayLabel = new Intl.DateTimeFormat("en-IN", {
  timeZone: "UTC", day: "numeric", month: "short", year: "numeric",
});
const shortDayLabel = new Intl.DateTimeFormat("en-IN", {
  timeZone: "UTC", day: "numeric", month: "short",
});
const hourLabel = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit",
});
const descriptions = {
  opening: "Equity carried into the session",
  fresh: "Fresh holding quotes",
  partial: "Includes earlier holding quotes",
  close: "Recorded paper close",
  pending: "Latest mark · close pending",
  "pending-partial": "Close pending · includes earlier holding quotes",
  incomplete: "Incomplete close · includes earlier holding quotes",
};
const partialKinds = ["partial", "pending-partial", "incomplete"];

function chartTime(time) {
  if (typeof time !== "object" || !time) return time;
  return `${time.year}-${String(time.month).padStart(2, "0")}-${String(time.day).padStart(2, "0")}`;
}

function pointLabel(time) {
  const key = chartTime(time);
  return typeof key === "number"
    ? `${dateTime(new Date(key * 1000))} IST`
    : dayLabel.format(new Date(key + "T00:00:00Z"));
}

export default function EquityChart({ points, daily }) {
  const container = useRef(null);
  const series = useRef(null);
  const chart = useRef(null);
  const firstDraw = useRef(true);
  const [hovered, setHovered] = useState(null);
  const visible = points.filter((point) => point.amount != null);
  const point = visible.find(({ time }) => time === hovered) ?? visible.at(-1);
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
        timeVisible: !daily,
        minimumHeight: 32,
        secondsVisible: false,
        borderColor: "#253246",
        tickMarkFormatter: (time, type) => {
          if (!daily) return hourLabel.format(new Date(time * 1000));
          const key = chartTime(time);
          return type === TickMarkType.Year ? key.slice(0, 4)
            : shortDayLabel.format(new Date(key + "T00:00:00Z"));
        },
      },
      localization: {
        priceFormatter: (value) => rupees(Math.round(value * 100)),
        timeFormatter: pointLabel,
      },
    });
    const line = instance.addAreaSeries({
      lineColor: "#79aaff",
      topColor: "rgba(121,170,255,.24)",
      bottomColor: "rgba(121,170,255,.01)",
      lineWidth: 2,
      priceLineVisible: false,
    });
    instance.subscribeCrosshairMove(({ time }) => setHovered(chartTime(time) ?? null));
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
  }, [daily]);
  useEffect(() => {
    if (!series.current) return;
    series.current.setData(points.map(({ time, amount, kind }) => {
      if (amount == null) return { time };
      return {
        time,
        value: amount / 100,
        ...(partialKinds.includes(kind) && {
          lineColor: "#eebd65",
          topColor: "rgba(238,189,101,.18)",
          bottomColor: "rgba(238,189,101,.01)",
        }),
      };
    }));
    series.current.applyOptions({ pointMarkersVisible: points.length < 4 });
    if (firstDraw.current && points.length) {
      chart.current.timeScale().fitContent();
      firstDraw.current = false;
    }
  }, [points]);
  return (
    <>
      <p className="equity-chart-mark">
        <strong>{rupees(point.amount)}</strong>
        <span>{pointLabel(point.time)}</span>
        <span className={partialKinds.includes(point.kind) ? "equity-partial" : ""}>
          {descriptions[point.kind]}
        </span>
      </p>
      <div ref={container} role="img" aria-label={daily ? "Daily paper equity in rupees" : "Session paper equity in rupees"} />
    </>
  );
}
