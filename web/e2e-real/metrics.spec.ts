import { existsSync, readFileSync } from 'node:fs';
import { performance } from 'node:perf_hooks';

import { expect, test, type Page, type Request } from '@playwright/test';

import { sendCommand, writeE2eReport } from './support/control';
import { deviceList, waitSynced } from './support/workbench';

interface GatewayMetrics {
  queue_capacity: number;
  connections_opened: number;
  active_connections: number;
  broadcast_events: number;
  max_queue_depth: number;
  is_closed: boolean;
}

interface ApiSnapshot {
  queries: number;
  in_flight: number;
  concurrency_peak: number;
  response_time_ms: {
    min: number | null;
    max: number | null;
    avg: number | null;
  };
}

function gatewayMetrics(): GatewayMetrics | null {
  const path = process.env.PHASE6_GATEWAY_METRICS;
  if (path === undefined || path.length === 0 || !existsSync(path)) {
    return null;
  }
  const raw: unknown = JSON.parse(readFileSync(path, 'utf8'));
  return raw as GatewayMetrics;
}

function requireGatewayMetrics(): GatewayMetrics {
  const metrics = gatewayMetrics();
  if (metrics === null) {
    throw new Error('gateway metrics file is missing');
  }
  return metrics;
}

async function waitGatewayActive(expected: number): Promise<void> {
  await expect
    .poll(() => gatewayMetrics()?.active_connections ?? -1, { timeout: 15_000 })
    .toBe(expected);
}

function createApiMeter(pages: Page[]): { snapshot: () => ApiSnapshot } {
  let queries = 0;
  let active = 0;
  let peak = 0;
  const starts = new Map<Request, number>();
  const durations: number[] = [];

  const onRequest = (request: Request): void => {
    if (!new URL(request.url()).pathname.startsWith('/api/v1/')) {
      return;
    }
    queries += 1;
    active += 1;
    peak = Math.max(peak, active);
    starts.set(request, performance.now());
  };
  const onFinished = (request: Request): void => {
    const started = starts.get(request);
    if (started === undefined) {
      return;
    }
    starts.delete(request);
    active = Math.max(0, active - 1);
    durations.push(Math.round((performance.now() - started) * 1000) / 1000);
  };

  for (const page of pages) {
    page.on('request', onRequest);
    page.on('requestfinished', onFinished);
    page.on('requestfailed', onFinished);
  }

  return {
    snapshot(): ApiSnapshot {
      const sorted = [...durations].sort((left, right) => left - right);
      return {
        queries,
        in_flight: active,
        concurrency_peak: peak,
        response_time_ms: {
          min: sorted[0] ?? null,
          max: sorted.at(-1) ?? null,
          avg:
            sorted.length === 0
              ? null
              : Math.round((sorted.reduce((sum, value) => sum + value, 0) / sorted.length) * 1000) /
                1000,
        },
      };
    },
  };
}

async function openSyncedPage(page: Page): Promise<void> {
  await page.goto('/');
  await waitSynced(page);
  await expect(deviceList(page).getByRole('button')).toHaveCount(3);
}

async function refreshAndWait(page: Page): Promise<void> {
  const paths = ['/api/v1/frames', '/api/v1/devices', '/api/v1/task-types', '/api/v1/tasks'];
  const responses = paths.map((path) =>
    page.waitForResponse(
      (response) =>
        response.request().method() === 'GET' && new URL(response.url()).pathname === path,
    ),
  );
  await page.getByRole('button', { name: '刷新快照' }).click();
  await Promise.all(responses);
}

test('P6-09 measures single-page and two-page queries, concurrency, response times, and WS queue depth', async ({
  context,
}) => {
  test.setTimeout(90_000);
  await expect.poll(() => gatewayMetrics() !== null).toBe(true);
  const baseline = requireGatewayMetrics();

  const singlePage = await context.newPage();
  await openSyncedPage(singlePage);
  await waitGatewayActive(1);
  const singleBefore = requireGatewayMetrics();
  const singleMeter = createApiMeter([singlePage]);
  await refreshAndWait(singlePage);
  await expect.poll(() => singleMeter.snapshot().in_flight).toBe(0);

  await sendCommand({
    op: 'set-pose',
    device_id: 'ROBOT-001',
    frame_id: 'map1',
    x: 11,
    y: 10,
    z: 0,
    yaw_deg: 0,
  });
  await expect(deviceList(singlePage).getByText(/map1 \(11\.00, 10\.00, 0\.00\) m/)).toBeVisible();
  const singleAfter = requireGatewayMetrics();
  const singleSnapshot = singleMeter.snapshot();
  expect(singleSnapshot.in_flight).toBe(0);
  await singlePage.close();
  await waitGatewayActive(0);

  const pairBefore = requireGatewayMetrics();
  const firstPage = await context.newPage();
  const secondPage = await context.newPage();
  await openSyncedPage(firstPage);
  await openSyncedPage(secondPage);
  await waitGatewayActive(2);
  const pairMeter = createApiMeter([firstPage, secondPage]);
  await Promise.all([refreshAndWait(firstPage), refreshAndWait(secondPage)]);
  await expect.poll(() => pairMeter.snapshot().in_flight).toBe(0);

  await sendCommand({
    op: 'set-pose',
    device_id: 'ROBOT-001',
    frame_id: 'map1',
    x: 12,
    y: 10,
    z: 0,
    yaw_deg: 0,
  });
  await expect(deviceList(firstPage).getByText(/map1 \(12\.00, 10\.00, 0\.00\) m/)).toBeVisible();
  await expect(deviceList(secondPage).getByText(/map1 \(12\.00, 10\.00, 0\.00\) m/)).toBeVisible();
  const pairAfter = requireGatewayMetrics();
  const pairSnapshot = pairMeter.snapshot();
  expect(pairSnapshot.in_flight).toBe(0);
  await firstPage.close();
  await secondPage.close();
  await waitGatewayActive(0);
  const finalGateway = requireGatewayMetrics();

  writeE2eReport({
    scenario: 'two_page_metrics',
    single_page: {
      ...singleSnapshot,
      ws_connections: singleAfter.connections_opened - baseline.connections_opened,
      ws_broadcast_events: singleAfter.broadcast_events - singleBefore.broadcast_events,
      ws_queue_peak: singleAfter.max_queue_depth,
      ws_active_after_close: 0,
    },
    two_pages: {
      ...pairSnapshot,
      independent_pages: 2,
      ws_connections: pairAfter.connections_opened - pairBefore.connections_opened,
      ws_broadcast_events: pairAfter.broadcast_events - pairBefore.broadcast_events,
      ws_queue_peak: pairAfter.max_queue_depth,
      ws_active_after_close: 0,
    },
    gateway: {
      queue_capacity: finalGateway.queue_capacity,
      connections_opened: finalGateway.connections_opened,
      active_connections: finalGateway.active_connections,
      broadcast_events: finalGateway.broadcast_events,
      max_queue_depth: finalGateway.max_queue_depth,
    },
  });
});
