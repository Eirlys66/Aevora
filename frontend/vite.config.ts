import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 开发期：Vite 跑 5173，/api 代理到后端 8081。
// 生产期：后端直接托管 dist，同源，不需要代理也不需要 CORS。
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8081",
        changeOrigin: false,
      },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    emptyOutDir: true,
  },
});
