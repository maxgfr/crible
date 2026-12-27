import { defineConfig, devices } from "@playwright/test";

const port = process.env.PORT ?? 4173;
const url = `http://localhost:${port}/`;

/** On the production build, for the API: `npm run test:e2e`. */
export default defineConfig({
  testDir: "e2e",
  fullyParallel: true,
  workers: 2,
  reporter: process.env.CI ? "github" : "list",
  use: { ...devices["Desktop Chrome"], baseURL: url, trace: "retain-on-failure" },
  webServer: { command: `npm run preview -- --port ${port} --strictPort`, url, reuseExistingServer: false },
});
