const deployedDashboard = window.location.hostname === "nexus-trade-gamma.vercel.app";
const base = deployedDashboard ? "" : (import.meta.env.VITE_API_BASE_URL || "").replace(/\/$/, "");
let pendingRead = Promise.resolve();

async function send(path, token, options) {
  const response = await fetch(base + path, {
    ...options,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(options.body ? { "Content-Type": "application/json" } : {}),
    },
    cache: "no-store",
  });
  const body = await response.json().catch(() => ({}));
  options.signal?.throwIfAborted();
  if (!response.ok) {
    const error = new Error(
      typeof body.detail === "string"
        ? body.detail
        : `Request failed (${response.status})`,
    );
    error.status = response.status;
    throw error;
  }
  return body;
}

async function read(path, token, options) {
  options.signal?.throwIfAborted();
  const controller = new AbortController();
  const abort = () => controller.abort(options.signal.reason);
  options.signal?.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(
    () => controller.abort(new DOMException("The data request timed out. Try again.", "TimeoutError")),
    18_000,
  );
  try {
    return await send(path, token, { ...options, signal: controller.signal });
  } finally {
    clearTimeout(timer);
    options.signal?.removeEventListener("abort", abort);
  }
}

async function readDashboard(path, token, options) {
  try {
    return await read(path, token, options);
  } catch (error) {
    if (options.signal?.aborted || (
      error.name !== "TimeoutError" && !(error instanceof TypeError) &&
      ![502, 503, 504].includes(error.status)
    )) throw error;
    return read(path, token, options);
  }
}

export function request(path, token, options = {}) {
  if ((options.method || "GET") !== "GET") return send(path, token, options);
  if (path === "/api/dashboard" || path.startsWith("/api/dashboard?")) {
    return readDashboard(path, token, options);
  }
  const result = pendingRead.then(() => read(path, token, options));
  pendingRead = result.catch(() => {});
  return result;
}
