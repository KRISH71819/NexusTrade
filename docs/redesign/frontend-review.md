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
