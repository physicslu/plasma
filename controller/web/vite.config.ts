import vinext from "vinext";
import { defineConfig, searchForWorkspaceRoot, type Plugin } from "vite";
import { fileURLToPath } from "node:url";
import { buildIdentityForVite } from "./build/build-identity.mjs";

// macOS Seatbelt blocks FSEvents, so Codex previews need polling for HMR.
const isCodexSeatbeltSandbox = process.env.CODEX_SANDBOX === "seatbelt";

// The development server of vinext takes a proxy.ts result, a rewrite to any
// URL included, from this header. A client must not supply it: the rewrite
// would reach the loopback Manager as the local Owner. Deleting the header here
// is not enough, so the request is refused. Product builds do not read it.
const refuseVinextContext: Plugin = {
  name: "refuse-vinext-context",
  configureServer(server) {
    server.middlewares.use((request, response, next) => {
      if (request.headers["x-vinext-mw-ctx"] === undefined) return next();
      response.statusCode = 400;
      response.end();
    });
  },
};

// Development, tests and product share one Node runtime; server routes read
// their settings from process.env. next.config.ts enables the standalone
// output for product builds.
export default defineConfig(({ command }) => ({
  server: {
    fs: { allow: [searchForWorkspaceRoot(process.cwd()), fileURLToPath(new URL("../../controller/bff/", import.meta.url))] },
    host: "0.0.0.0",
    // Both names terminate at the same SWPC Web runtime. The public name is
    // a Preview/Mock ingress only; it must never become a Browser-owned
    // remote Gateway/API base. The Tailscale name remains a private
    // engineering/operations ingress.
    allowedHosts: [
      "terminal.local",
      "plasma.open4th.com",
      "swpc.tail820e64.ts.net",
    ],
    ...(isCodexSeatbeltSandbox
      ? { watch: { useFsEvents: false, usePolling: true } }
      : {}),
  },
  define: {
    __PLASMA_BUILD_IDENTITY__: JSON.stringify(buildIdentityForVite({ mode: command === "serve" ? "dev" : "build" })),
  },
  plugins: [refuseVinextContext, vinext()],
}));
