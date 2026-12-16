import path from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// Built into ../static, which `code-intel serve` mounts at /explorer.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  base: "/explorer/",
  resolve: { alias: { "@": path.resolve(__dirname, "./src") } },
  build: {
    outDir: "../static",
    emptyOutDir: true,
    sourcemap: false,
    chunkSizeWarningLimit: 1600,
  },
  server: {
    proxy: {
      "/api/mcp": "http://localhost:8765",
      "/health": "http://localhost:8765",
    },
  },
});
