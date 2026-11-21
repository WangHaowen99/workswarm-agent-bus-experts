// One script, no hashed chunks: the Gateway serves frontend/dist from
// /api/.../plugins/expert-bus/assets/, so every URL is relative. CSS is
// imported as a string and injected by main.tsx; avatars live in public/img.
import { defineConfig } from "vite";

export default defineConfig({
  base: "./",
  esbuild: { jsx: "automatic" },
  build: {
    outDir: "../frontend/dist",
    emptyOutDir: true,
    target: "es2020",
    cssCodeSplit: false,
    modulePreload: false,
    rollupOptions: { output: { entryFileNames: "app.js", inlineDynamicImports: true } },
  },
});
