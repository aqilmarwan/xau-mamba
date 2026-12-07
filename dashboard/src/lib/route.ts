import { useEffect, useState } from "react";

export type Route = { page: "live" } | { page: "backtests"; runId: string | null };

/** Hash routes: `#/` live, `#/backtests`, `#/backtests/<run_id>`. No server support needed. */
export function parseRoute(hash: string): Route {
  const parts = hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  if (parts[0] === "backtests") {
    const id = parts[1];
    return { page: "backtests", runId: id ? decodeURIComponent(id) : null };
  }
  return { page: "live" };
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseRoute(window.location.hash));
  useEffect(() => {
    const on = () => setRoute(parseRoute(window.location.hash));
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

export const runHref = (id: string) => `#/backtests/${encodeURIComponent(id)}`;
