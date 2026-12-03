# Frontend review · 3 December 2026

Unslop Anything treatment for the existing trading workspace. The operator's recurring tasks are checking today's allocation status, opening the evidence for a stock, and tracing the resulting order or cancellation.

The redesign keeps the existing routes and portfolio controls in their familiar sections. Overview leads with the allocation status, entry window, risk state and latest review. Rankings shows coverage through the decision, searchable and filterable stock evidence, actual share targets, the spread check and binding portfolio limits. The current snapshot is available before the first review. Activity shows the recorded order and risk timelines. Research stays in its existing tab.

| Criterion | Before | After |
| --- | --- | --- |
| Task path | 1 · Rankings and orders were disconnected | 4 · Overview links to the signed-in review and its per-stock evidence |
| Truth | 2 · Generic order reasons hid the guard that bound sizing | 3 · Archived reviews carry actual traces. Older reviews retain their recorded summary |
| Web navigation | 2 · Views used in-memory navigation | 4 · The original views have direct hash links and browser back works |
| States and input | 2 · No evidence workflow | 4 · Waiting, no-match and request-error states are distinct, with retry |
| Access | 3 · Controls were reachable by keyboard | 3 · Named inputs, selected rows, focus, and reflow checked in Edge |
| Specificity | 2 · Repeated dashboard cards | 4 · Market coverage, order decisions and evidence establish the layout |

The browser audit used an isolated synthetic journal at 375, 768, 1280 and 1920 pixels, including a 384-pixel reflow check. It covered keyboard selection, search, order filtering, snapshot switching, retry, history navigation and paper stop. The existing light palette was also exercised with a dark system preference and reduced motion. A screen-reader session and performance profiling remain outside this check. The detector's shared font-fallback finding was kept with the existing Inter typography.

The original and revised browser images are available locally under `.nexus/ui-review`. [Unslop Anything](https://github.com/erkamyaman/unslop-anything)

## Chart-first trading workspace

The operator wanted the stock research and charting access they had in System A. The terminal opens on the Nifty 500 chart. The symbol panel searches Upstox's NSE cash-equity directory and can switch between a browser-local watchlist, journal rankings and holdings. Desktop places symbols and instrument details alongside the chart. Narrow viewports put the symbol strip above the chart and details below.

Daily and 15-minute views support candle inspection, volume, 20- and 50-bar averages and journal paper fill markers. The price header compares the last chart candle with the previous candle. Daily history and the current intraday window can end on different dates because they are separate Upstox feeds. Both expose their actual last candle timestamp. The instrument panel shows available price statistics, the book's momentum inputs, paper holdings and tagged headlines from the journal. Stock names in the journal link back to the chart, and the chart links to allocation evidence by instrument key.

The two new read-only endpoints use the existing private operator credential and Upstox client. The instrument directory and a bounded candle cache are in memory. Chart data is independent of the evidence used for allocations. The scheduler, risk policy, paper execution and Dhan activation use the same paths as before.

The local browser check used real Upstox data with a disposable paper journal. It verified symbol search, benchmark and RELIANCE candles, interval and range changes, watchlist changes, the allocation evidence link, and layouts at 375, 768, 1280 and 1920 pixels. The updated HTTP test checks private access, the NSE-equity allowlist, candle validation and cache reuse. Screenshots are under `.nexus/ui-review`.

Space commit `8aac6cc` adds the two chart endpoints to the existing Paper worker. The release context matched all 46 packaged backend files. The hosted endpoint returned the NSE instrument directory with 2,797 entries including the benchmark. Private API checks loaded 277 daily candles each for the benchmark and RELIANCE plus 200 intraday RELIANCE candles. Public chart access returned 401. Atlas remained connected in Paper mode. The full regression suite passed all 40 tests with disposable MongoDB.

Production browser checks found stalled requests after cross-origin authorization preflights. The dashboard now requests its API on the same origin, with a Vercel rewrite to the existing Space. The rewrite disables CDN caching and the Space still checks the operator credential. Local and self-hosted builds keep their configurable API URL. [Vercel external rewrites](https://vercel.com/docs/routing/rewrites#caching-rewrites-to-external-origins)

The browser also stalled when sending several authorized reads in parallel on that connection. Read requests run in order with an 18-second per-request timeout, and the market view asks for the selected chart before the symbol directory. Operator POST controls still dispatch immediately.
