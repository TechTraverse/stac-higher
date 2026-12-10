/// <reference types="vitest/config" />
import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./vitest.setup.ts"],
    exclude: ["node_modules", "dist", "e2e"],
    projects: [
      // Everything except the Astro container tests, with the settings above.
      {
        extends: true,
        test: { name: "unit", exclude: ["src/**/*.container.test.ts", "src/__tests__/helm/**"] },
      },
      // Chart tests shell out to `helm template` (50-100 ms each when idle, several
      // times that on a loaded CI runner) and many tests render 10-25 times. One
      // generous timeout here instead of a magic number per test (#261).
      {
        extends: true,
        test: { name: "helm", include: ["src/__tests__/helm/**/*.test.ts"], testTimeout: 60_000 },
      },
      // `*.container.test.ts` render real `.astro` pages through Astro's
      // Container API, which needs Astro's own Vite plugins (#194).
      "./vitest.container.config.ts",
    ],
  },
  resolve: {
    alias: {
      "@/": new URL("./src/", import.meta.url).pathname,
      "@shared/": new URL("../packages/shared/src/", import.meta.url).pathname,
    },
  },
});
