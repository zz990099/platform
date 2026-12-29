import { defineConfig, devices } from '@playwright/test';

const baseURL = process.env.GATEWAY_URL;
if (baseURL === undefined || baseURL.length === 0) {
  throw new Error('GATEWAY_URL is required for the delivered-bundle Playwright suite');
}

export default defineConfig({
  testDir: './e2e-bundle',
  fullyParallel: false,
  workers: 1,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  timeout: 300_000,
  expect: {
    timeout: 30_000,
  },
  reporter: [
    ['list'],
    [
      'junit',
      {
        outputFile: process.env.PLAYWRIGHT_JUNIT_OUTPUT ?? './coverage/playwright-bundle-junit.xml',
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
