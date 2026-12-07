import { Nav } from "./components/Nav";
import { useRoute } from "./lib/route";
import { BacktestPage } from "./pages/BacktestPage";
import { LivePage } from "./pages/LivePage";

/**
 * The live page stays MOUNTED while another page is shown (only hidden), so the WebSocket,
 * the stale-data detection and the browser notifications keep working everywhere.
 */
export function App() {
  const route = useRoute();
  return (
    <div className="app">
      <div hidden={route.page !== "live"}>
        <LivePage nav={<Nav route={route} />} />
      </div>
      {route.page === "backtests" ? (
        <>
          <header className="topbar">
            <div className="brand">
              <span className="logo" aria-hidden="true" />
              <strong>xau-exec</strong>
            </div>
            <Nav route={route} />
          </header>
          <BacktestPage runId={route.runId} />
        </>
      ) : null}
    </div>
  );
}
