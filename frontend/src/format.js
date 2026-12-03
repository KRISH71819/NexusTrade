const currency = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  maximumFractionDigits: 2,
});

const clock = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata",
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
});

export const rupees = (paise) =>
  paise == null ? "—" : currency.format(paise / 100);
export const dateTime = (value) =>
  value ? clock.format(new Date(value)) : "—";
export const pct = (number) => (number == null ? "—" : number.toFixed(2) + "%");
