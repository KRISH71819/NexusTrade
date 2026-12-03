const deployedDashboard = window.location.hostname === "nexus-trade-gamma.vercel.app";
const base = deployedDashboard ? "" : (import.meta.env.VITE_API_BASE_URL || "").replace(/\/$/, "");

export async function request(path, token, options = {}) {
  const response = await fetch(base + path, {
    ...options,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(options.body ? { "Content-Type": "application/json" } : {}),
    },
    cache: "no-store",
  });
  const body = await response.json().catch(() => ({}));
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
