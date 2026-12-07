import type { Route } from "../lib/route";

export function Nav(props: { route: Route }) {
  return (
    <nav className="nav" aria-label="Pages">
      <a href="#/" aria-current={props.route.page === "live" ? "page" : undefined}>
        Live
      </a>
      <a href="#/backtests" aria-current={props.route.page === "backtests" ? "page" : undefined}>
        Backtests
      </a>
    </nav>
  );
}
