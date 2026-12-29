import { randomUUID } from 'node:crypto';
import { existsSync, readFileSync, rmSync } from 'node:fs';

import { expect, test, type Page, type WebSocketRoute } from '@playwright/test';

import type {
  Device,
  DevicesResponse,
  TaskInfo,
  TaskListResponse,
  TaskSummary,
} from '../src/api/types';
import {
  readMarker,
  sendCommand,
  signalPath,
  waitForMarker,
  writeE2eReport,
  writeSignal,
} from './support/control';
import {
  deviceList,
  fetchDevices,
  fetchJson,
  getTask,
  listTasks,
  taskDetails,
  waitForResource,
  waitForTaskStatus,
  waitSynced,
} from './support/workbench';

interface GatewayMetrics {
  queue_capacity: number;
  connections_opened: number;
  active_connections: number;
  open_sender_tasks: number;
  queued_frames: number;
  broadcast_events: number;
  max_queue_depth: number;
  is_closed: boolean;
  sdk_subscription_count: number | null;
  dropped_terminal_task_ids: string[];
  resource_failures: string[];
  slow_connections_opened: number;
  slow_connections_closed: number;
  overflow_connections: number;
  slow_sender_pause_events: number;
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

async function setRobotPose(x: number): Promise<void> {
  await sendCommand({
    op: 'set-pose',
    device_id: 'ROBOT-001',
    frame_id: 'map1',
    x,
    y: 10,
    z: 0,
    yaw_deg: 0,
  });
}

function robotCard(page: Page) {
  return deviceList(page).getByRole('button').filter({ hasText: 'ROBOT-001' });
}

function deviceById(devices: DevicesResponse, deviceId: string): Device {
  const found = devices.devices.find((device) => device.device_id === deviceId);
  if (found === undefined) {
    throw new Error(`device ${deviceId} is missing from the response`);
  }
  return found;
}

async function showTask(page: Page, taskId: string): Promise<void> {
  const card = page
    .locator('section[aria-label="最近任务"]')
    .getByRole('button', { name: new RegExp(taskId) });
  await expect(card).toContainText('SUCCEEDED');
  await card.click();
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await expect(taskDetails(page).getByText('最终位置：map2 (20.00, 35.00, 0.00) m')).toBeVisible();
}

async function waitForTerminalTaskList(page: Page, taskId: string): Promise<TaskSummary> {
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    const response = await page.waitForResponse(
      (candidate) =>
        candidate.request().method() === 'GET' &&
        new URL(candidate.url()).pathname === '/api/v1/tasks',
      { timeout: 7_000 },
    );
    const body = (await response.json()) as TaskListResponse;
    const summary = body.tasks.find((task) => task.task_id === taskId);
    if (summary?.status === 'SUCCEEDED') {
      return summary;
    }
  }
  throw new Error(`task ${taskId} was not discovered as terminal by list polling`);
}

test('A7-07 slow connection isolation and reconnect', async ({ context }) => {
  test.setTimeout(120_000);
  await expect.poll(() => gatewayMetrics() !== null).toBe(true);

  let blockSlowReconnect = false;
  let blockedReconnectAttempts = 0;
  const slowRouteState: { route: WebSocketRoute | null } = { route: null };

  const fastPage = await context.newPage();
  await fastPage.goto('/');
  await waitSynced(fastPage);
  await waitGateway((metrics) => metrics.active_connections === 1, 'fast page connection');

  writeSignal('mark-next-slow.json');
  const slowPage = await context.newPage();
  await slowPage.routeWebSocket(
    (url) => url.pathname === '/api/v1/events',
    async (socket) => {
      if (blockSlowReconnect) {
        blockedReconnectAttempts += 1;
        await socket.close({ code: 1011, reason: 'phase7-reconnect-blocked' });
        return;
      }
      socket.connectToServer();
      slowRouteState.route = socket;
    },
  );
  await slowPage.goto('/');
  await waitSynced(slowPage);
  await waitGateway(
    (metrics) => metrics.active_connections === 2 && metrics.slow_connections_opened === 1,
    'slow page connection registration',
  );

  blockSlowReconnect = true;
  writeSignal('pause-slow-sender.json');
  await setRobotPose(11);
  await waitForMarker('slow-sender-paused.json');
  await waitGateway(
    (metrics) => metrics.slow_sender_pause_events >= 1 && metrics.slow_connections_opened === 1,
    'slow sender pause',
  );

  for (let x = 12; x <= 18; x += 1) {
    await setRobotPose(x);
  }
  await waitGateway(
    (metrics) =>
      metrics.overflow_connections >= 1 &&
      metrics.slow_connections_closed >= 1 &&
      metrics.active_connections === 1,
    'slow connection queue overflow and closure',
  );
  await expect(slowPage.getByTestId('connection-status')).toHaveText('未同步（只读）');
  await expect.poll(() => blockedReconnectAttempts, { timeout: 15_000 }).toBeGreaterThanOrEqual(1);

  await setRobotPose(19);
  await setRobotPose(20);
  await expect(deviceList(fastPage).getByText(/map1 \(20\.00, 10\.00, 0\.00\) m/)).toBeVisible();
  const devicesResponse = await context.request.get('/api/v1/devices');
  expect(devicesResponse.status()).toBe(200);
  const devices = (await devicesResponse.json()) as DevicesResponse;
  expect(devices.devices).toHaveLength(3);

  const submitted = await fetchJson<TaskInfo>(fastPage, '/api/v1/tasks', {
    method: 'POST',
    body: {
      request_id: randomUUID(),
      task_type: 'move_to',
      params: {
        device_id: 'UAV-001',
        target: {
          local: {
            frame_id: 'map2',
            x: 20,
            y: 35,
            z: 0,
          },
        },
        speed_mps: 1,
      },
    },
  });
  expect(submitted.status).toBe(202);
  const taskId = submitted.body.summary.task_id;
  await waitForMarker(`enqueued-${taskId}.json`);
  writeSignal(`start-${taskId}.json`, { task_id: taskId });
  await waitForMarker(`started-${taskId}.json`);
  await sendCommand({ op: 'advance', seconds: 32 });
  await waitForMarker(`finished-${taskId}.json`);
  await waitForTaskStatus(fastPage, taskId, 'SUCCEEDED');
  await waitForResource(fastPage, 'UAV-001', { status: 'FREE' });
  expect(readMarker<{ count: number }>('enqueue-count.json').count).toBe(1);

  rmSync(signalPath('pause-slow-sender.json'), { force: true });
  blockSlowReconnect = false;
  await slowPage.reload();
  await waitSynced(slowPage);
  await waitGateway(
    (metrics) => metrics.active_connections === 2 && metrics.connections_opened >= 3,
    'slow page reconnection',
  );

  await showTask(fastPage, taskId);
  await showTask(slowPage, taskId);
  const [fastTasks, slowTasks] = await Promise.all([listTasks(fastPage), listTasks(slowPage)]);
  const [fastTask, slowTask] = await Promise.all([
    getTask(fastPage, taskId),
    getTask(slowPage, taskId),
  ]);
  const [fastDevices, slowDevices] = await Promise.all([
    fetchDevices(fastPage),
    fetchDevices(slowPage),
  ]);
  expect(slowTasks).toEqual(fastTasks);
  expect(slowTask).toEqual(fastTask);
  expect(slowDevices).toEqual(fastDevices);

  const finalInfo = await getTask(slowPage, taskId);
  const reconnectRoute = slowRouteState.route;
  if (reconnectRoute === null) {
    throw new Error('reconnected slow page WebSocket route is missing');
  }
  const staleSummary = {
    task_id: finalInfo.summary.task_id,
    task_type: finalInfo.summary.task_type,
    status: 'RUNNING',
    revision: '0',
  };
  reconnectRoute.send(
    JSON.stringify({
      type: 'task.state',
      data: staleSummary,
    }),
  );
  await slowPage.waitForTimeout(300);
  await expect(taskDetails(slowPage).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await expect(taskDetails(slowPage).getByText('RUNNING', { exact: true })).toHaveCount(0);
  await expect(
    taskDetails(slowPage).getByText('最终位置：map2 (20.00, 35.00, 0.00) m'),
  ).toBeVisible();

  await Promise.all([fastPage.close(), slowPage.close()]);
  await waitGateway(
    (metrics) =>
      metrics.active_connections === 0 &&
      metrics.open_sender_tasks === 0 &&
      metrics.queued_frames === 0,
    'WebSocket connection and queue cleanup',
  );

  writeE2eReport({
    scenario: 'a7_07_slow_connection',
    task_id: taskId,
    fast_snapshot_equals_slow: true,
    stale_frame_ignored: true,
    blocked_reconnect_attempts: blockedReconnectAttempts,
  });
});

test('A7-07 dropped terminal and resource recovery', async ({ page }) => {
  test.setTimeout(120_000);
  const pageRouteState: { route: WebSocketRoute | null } = { route: null };
  let refreshResultPosts = 0;
  page.on('request', (request) => {
    if (
      request.method() === 'POST' &&
      new URL(request.url()).pathname.endsWith('/refresh-result')
    ) {
      refreshResultPosts += 1;
    }
  });
  await page.routeWebSocket(
    (url) => url.pathname === '/api/v1/events',
    (socket) => {
      socket.connectToServer();
      pageRouteState.route = socket;
    },
  );
  await page.goto('/');
  await waitSynced(page);

  const submitted = await fetchJson<TaskInfo>(page, '/api/v1/tasks', {
    method: 'POST',
    body: {
      request_id: randomUUID(),
      task_type: 'move_to',
      params: {
        device_id: 'UAV-001',
        target: {
          local: {
            frame_id: 'map2',
            x: 20,
            y: 35,
            z: 0,
          },
        },
        speed_mps: 1,
      },
    },
  });
  expect(submitted.status).toBe(202);
  const uavTaskId = submitted.body.summary.task_id;
  await waitForMarker(`enqueued-${uavTaskId}.json`);
  writeSignal(`start-${uavTaskId}.json`, { task_id: uavTaskId });
  await waitForMarker(`started-${uavTaskId}.json`);
  const taskCard = page
    .locator('section[aria-label="最近任务"]')
    .getByRole('button', { name: new RegExp(uavTaskId) });
  await expect(taskCard).toContainText('RUNNING');

  writeSignal(`drop-terminal-${uavTaskId}.json`, { task_id: uavTaskId });
  const terminalListPromise = waitForTerminalTaskList(page, uavTaskId);
  await sendCommand({ op: 'advance', seconds: 32 });
  await waitForMarker(`finished-${uavTaskId}.json`);
  await waitGateway(
    (metrics) => metrics.dropped_terminal_task_ids.includes(uavTaskId),
    'dropped terminal task event',
  );
  expect(refreshResultPosts).toBe(0);

  const listedTask = await terminalListPromise;
  expect(listedTask.status).toBe('SUCCEEDED');
  await expect(taskCard).toContainText('SUCCEEDED');
  expect(refreshResultPosts).toBe(0);

  const detailResponsePromise = page.waitForResponse(
    (response) =>
      response.request().method() === 'GET' &&
      new URL(response.url()).pathname === `/api/v1/tasks/${uavTaskId}`,
  );
  await taskCard.click();
  const detailResponse = await detailResponsePromise;
  expect(detailResponse.status()).toBe(200);
  const detail = (await detailResponse.json()) as TaskInfo;
  expect(detail.summary.revision).toBe(listedTask?.revision);
  expect(detail.result).toBeDefined();
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await expect(taskDetails(page).getByText('最终位置：map2 (20.00, 35.00, 0.00) m')).toBeVisible();
  expect(refreshResultPosts).toBe(0);

  const finalPageRoute = pageRouteState.route;
  if (finalPageRoute === null) {
    throw new Error('page WebSocket route is missing');
  }
  const staleSummary: TaskSummary = {
    task_id: detail.summary.task_id,
    task_type: detail.summary.task_type,
    status: 'RUNNING',
    revision: '0',
  };
  finalPageRoute.send(
    JSON.stringify({
      type: 'task.state',
      data: staleSummary,
    }),
  );
  await page.waitForTimeout(300);
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await expect(taskDetails(page).getByText('RUNNING', { exact: true })).toHaveCount(0);
  expect(refreshResultPosts).toBe(0);

  const robotSubmit = await fetchJson<TaskInfo>(page, '/api/v1/tasks', {
    method: 'POST',
    body: {
      request_id: randomUUID(),
      task_type: 'move_to',
      params: {
        device_id: 'ROBOT-001',
        target: {
          local: {
            frame_id: 'map1',
            x: 10.2,
            y: 10,
            z: 0,
          },
        },
        speed_mps: 1,
      },
    },
  });
  expect(robotSubmit.status).toBe(202);
  const robotTaskId = robotSubmit.body.summary.task_id;
  await waitForMarker(`enqueued-${robotTaskId}.json`);
  writeSignal(`start-${robotTaskId}.json`, { task_id: robotTaskId });
  await waitForMarker(`started-${robotTaskId}.json`);
  await waitForResource(page, 'ROBOT-001', {
    status: 'OCCUPIED',
    owner_task_id: robotTaskId,
    ref_count: 1,
  });

  const occupiedResponse = page.waitForResponse(
    (response) =>
      response.request().method() === 'GET' &&
      new URL(response.url()).pathname === '/api/v1/devices',
  );
  await page.getByRole('button', { name: '刷新快照' }).click();
  expect((await occupiedResponse).status()).toBe(200);
  await expect(robotCard(page)).toContainText('资源占用');

  await page.waitForResponse(
    (response) =>
      response.request().method() === 'GET' &&
      new URL(response.url()).pathname === '/api/v1/devices',
    { timeout: 5_000 },
  );
  writeSignal('fail-resource-ROBOT-001-once.json');
  const failedDevicesPromise = page.waitForResponse(
    (response) =>
      response.request().method() === 'GET' &&
      new URL(response.url()).pathname === '/api/v1/devices',
  );
  await page.getByRole('button', { name: '刷新快照' }).click();
  const failedResponse = await failedDevicesPromise;
  expect(failedResponse.status()).toBe(200);
  const failedDevices = (await failedResponse.json()) as DevicesResponse;
  expect(deviceById(failedDevices, 'ROBOT-001').resource.status).toBe('UNKNOWN');
  expect(deviceById(failedDevices, 'UAV-001').resource.status).toBe('FREE');
  expect(deviceById(failedDevices, 'DOG-001').resource.status).toBe('FREE');
  await expect(robotCard(page)).toContainText('占用未知');
  const cards = deviceList(page).getByRole('button');
  await expect(cards.filter({ hasText: 'UAV-001' })).toContainText('资源空闲');
  await expect(cards.filter({ hasText: 'DOG-001' })).toContainText('资源空闲');

  const restoredDevicesPromise = page.waitForResponse(
    (response) =>
      response.request().method() === 'GET' &&
      new URL(response.url()).pathname === '/api/v1/devices',
  );
  await page.getByRole('button', { name: '刷新快照' }).click();
  const restoredResponse = await restoredDevicesPromise;
  expect(restoredResponse.status()).toBe(200);
  const restoredDevices = (await restoredResponse.json()) as DevicesResponse;
  expect(deviceById(restoredDevices, 'ROBOT-001').resource.status).toBe('OCCUPIED');
  await expect(robotCard(page)).toContainText('资源占用');
  await expect(robotCard(page)).not.toContainText('占用未知');

  await sendCommand({ op: 'advance', seconds: 1 });
  await waitForMarker(`finished-${robotTaskId}.json`);
  await waitForTaskStatus(page, robotTaskId, 'SUCCEEDED');
  await waitForResource(page, 'ROBOT-001', { status: 'FREE' });
  const freeDevicesPromise = page.waitForResponse(
    (response) =>
      response.request().method() === 'GET' &&
      new URL(response.url()).pathname === '/api/v1/devices',
  );
  await page.getByRole('button', { name: '刷新快照' }).click();
  const freeResponse = await freeDevicesPromise;
  expect(freeResponse.status()).toBe(200);
  const freeDevices = (await freeResponse.json()) as DevicesResponse;
  expect(deviceById(freeDevices, 'ROBOT-001').resource.status).toBe('FREE');
  await expect(robotCard(page)).toContainText('资源空闲');
  expect(refreshResultPosts).toBe(0);

  writeE2eReport({
    scenario: 'a7_07_snapshot_recovery',
    uav_task_id: uavTaskId,
    robot_task_id: robotTaskId,
    list_discovered_terminal: true,
    detail_same_revision_result_filled: true,
    stale_summary_ignored: true,
    resource_unknown_after_failure: true,
    other_resources_preserved: true,
    resource_restored_after_success: true,
    resource_final_free: true,
    refresh_result_posts: refreshResultPosts,
  });
});
