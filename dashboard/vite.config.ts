/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The API serves the built dashboard itself in production (same origin, so the phone only
// needs one URL). In dev, Vite proxies the API paths to the engine on 127.0.0.1:8787.
const API = "http://127.0.0.1:8787";
const paths = ["/state", "/limits", "/trades", "/equity", "/risk-events", "/latency", "/backtests", "/kill"];

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    proxy: {
      ...Object.fromEntries(paths.map((p) => [p, API])),
      "/ws": { target: API, ws: true },
    },
  },
  build: { outDir: "dist", sourcemap: false, target: "es2022" },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    css: false,
  },
});
