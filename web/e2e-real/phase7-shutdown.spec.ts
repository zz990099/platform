import { existsSync, readFileSync } from 'node:fs';

import { expect, test, type APIRequestContext } from '@playwright/test';

import type { Device, TaskInfo } from '../src/api/types';
import { sendCommand, waitForMarker, writeE2eReport, writeSignal } from './support/control';
import { submitUavTarget, taskDetails, waitSynced } from './support/workbench';

interface GatewayMetrics {
  active_connections: number;
  open_sender_tasks: number;
  queued_frames: number;
  is_closed: boolean;
}

function gatewayMetrics(): GatewayMetrics | null {
  const path = process.env.PHASE6_GATEWAY_METRICS;
  if (path === undefined || path.length === 0 || !existsSync(path)) {
    return null;
  }
  const raw: unknown = JSON.parse(readFileSync(path, 'utf8'));
  if (typeof raw !== 'object' || raw === null) {
    throw new Error('gateway metrics must be a JSON object');
  }
  return raw as GatewayMetrics;
}

async function waitGateway(
  predicate: (metrics: GatewayMetrics) => boolean,
  message: string,
): Promise<void> {
  await expect
    .poll(
      () => {
        const metrics = gatewayMetrics();
        return metrics !== null && predicate(metrics);
      },
      { timeout: 15_000, message },
    )
    .toBe(true);
}

async function getJson<T>(request: APIRequestContext, path: string): Promise<T> {
  const response = await request.get(path);
  expect(response.status()).toBe(200);
  return (await response.json()) as T;
}

test('A7-08 browser exit does not cancel remote task', async ({ page, request }) => {
  test.setTimeout(120_000);
  await expect.poll(() => gatewayMetrics() !== null).toBe(true);
  await page.goto('/');
  await waitSynced(page);

  const submitted = await submitUavTarget(page, {
    x: 20,
    y: 35,
    speedMps: 1,
  });
  const taskId = submitted.submit.taskInfo.summary.task_id;
  await waitForMarker(`enqueued-${taskId}.json`);
  writeSignal(`start-${taskId}.json`, { task_id: taskId });
  await waitForMarker(`started-${taskId}.json`);
  await expect(taskDetails(page).getByText('RUNNING', { exact: true })).toBeVisible();
  await waitGateway((metrics) => metrics.active_connections === 1, 'browser WebSocket before exit');

  await page.close();
  await waitGateway(
    (metrics) =>
      metrics.active_connections === 0 &&
      metrics.open_sender_tasks === 0 &&
      metrics.queued_frames === 0,
    'browser WebSocket cleanup after exit',
  );
  const afterClose = await getJson<TaskInfo>(request, `/api/v1/tasks/${taskId}`);
  expect(afterClose.summary.status).toBe('RUNNING');

  await sendCommand({ op: 'advance', seconds: 32 });
  await waitForMarker(`finished-${taskId}.json`);
  await expect
    .poll(
      async () => (await getJson<TaskInfo>(request, `/api/v1/tasks/${taskId}`)).summary.status,
      { timeout: 15_000 },
    )
    .toBe('SUCCEEDED');
  await expect
    .poll(async () => (await getJson<Device>(request, '/api/v1/devices/UAV-001')).resource.status, {
      timeout: 15_000,
    })
    .toBe('FREE');

  writeE2eReport({
    scenario: 'a7_08_browser_exit',
    task_id: taskId,
    websocket_active_after_close: 0,
    open_sender_tasks_after_close: 0,
    queued_frames_after_close: 0,
    final_task_status: 'SUCCEEDED',
    final_resource_status: 'FREE',
  });
});
