import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

// The browser always talks to same-origin /api and /demo; this dev/preview proxy forwards them.
//   VITE_AMBERD_URL  amberd base URL (default http://127.0.0.1:8700)
//   VITE_DEMO_URL    demo-control service base URL (issue #16; default http://127.0.0.1:8710)
//   VITE_AMBER_TOKEN bearer token the app sends (must equal amberd's AMBER_TOKEN when that is set)
//   MC_ALLOWED_HOSTS hosted demo only: "all" or comma-separated host names the preview server answers for
//                    (Vite rejects unknown Host headers by default, e.g. a *.hf.space or *.onrender.com domain)
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, ".", ["VITE_", "MC_"]);
  const proxy = {
    "/api": { target: env.VITE_AMBERD_URL || "http://127.0.0.1:8700", changeOrigin: true },
    "/demo": { target: env.VITE_DEMO_URL || "http://127.0.0.1:8710", changeOrigin: true },
  };
  const hosts = env.MC_ALLOWED_HOSTS?.trim();
  const allowedHosts = !hosts ? undefined : hosts === "all" ? true : hosts.split(",").map((h: string) => h.trim());
  return {
    plugins: [react()],
    server: { port: 5173, proxy, allowedHosts },
    preview: { port: 5173, proxy, allowedHosts },
  };
});
