# NexusTrade private dashboard

Run `npm ci` and `npm run dev` here, with the backend running on port 8000. Vite proxies local API requests. For a separately hosted build, set `VITE_API_BASE_URL` to the HTTPS backend origin and allow the dashboard origin via the backend's `FRONTEND_URL`. Run `npm run build` to produce `dist/`.

Sign in with the operator token. The browser keeps the token in memory for that tab. The dashboard reads the selected paper book every five seconds. It shows equity, observed positions, ranks, fees, fills and research. The weekly book is a separate comparison. Dhan account cash and live status are distinctly labelled when an eligible live worker is available.
