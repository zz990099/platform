import { defineConfig, devices } from '@playwright/test';

const baseURL = process.env.GATEWAY_URL;
if (baseURL === undefined || baseURL.length === 0) {
  throw new Error('GATEWAY_URL is required for the real-site Playwright suite');
}

export default defineConfig({
  testDir: './e2e-real',
  outputDir: process.env.PLAYWRIGHT_OUTPUT_DIR ?? './test-results',
  fullyParallel: false,
  workers: 1,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  timeout: 90_000,
  expect: {
    timeout: 20_000,
  },
  reporter: [
    ['list'],
    [
      'junit',
      {
        outputFile: process.env.PLAYWRIGHT_JUNIT_OUTPUT ?? './coverage/playwright-real-junit.xml',
      },
    ],
  ],
  use: {
    baseURL,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        channel: process.env.PLAYWRIGHT_CHANNEL ?? 'chrome',
      },
    },
  ],
});
