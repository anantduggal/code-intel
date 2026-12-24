import path from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Built into ../static, which `code-intel serve` mounts at /explorer.
export default defineConfig({
  plugins: [react()],
  base: "/explorer/",
  resolve: { alias: { "@": path.resolve(__dirname, "./src") } },
  build: {
    outDir: "../static",
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    proxy: {
      "/api/mcp": "http://localhost:8765",
      "/health": "http://localhost:8765",
    },
  },
});
