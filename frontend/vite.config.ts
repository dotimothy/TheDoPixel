import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": { target: "http://127.0.0.1:8741", ws: true },
      "/metrics": "http://127.0.0.1:8741"
    }
  },
  build: {
    outDir: "dist",
    sourcemap: true
  }
});

