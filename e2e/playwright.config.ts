import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "tests",
  timeout: 120_000,
  workers: 1,
  reporter: "list",
  use: {
    baseURL: process.env.SITE ?? "http://127.0.0.1:8000",
    viewport: { width: 1280, height: 860 },
    screenshot: "only-on-failure",
  },
});
