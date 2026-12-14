import { dateTime } from "./format";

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
    "nse-adaptive-v2": "Adaptive intraday and short swings",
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
