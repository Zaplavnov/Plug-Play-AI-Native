import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The widget ships as one ES module. assistant-ui and the AG-UI client are
// bundled in; React comes from the host application.
export default defineConfig({
  plugins: [react()],
  build: {
    lib: { entry: "src/index.ts", formats: ["es"], fileName: "index" },
    rollupOptions: { external: ["react", "react-dom", "react/jsx-runtime"] },
  },
});
