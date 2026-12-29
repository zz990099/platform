import { randomUUID } from 'node:crypto';
import { mkdirSync, renameSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';

import { expect, test, type Page, type WebSocketRoute } from '@playwright/test';

import type {
  Device,
  Resource,
  SubmitTaskRequest,
  TaskInfo,
  TaskStatus,
  TaskTypesResponse,
} from '../src/api/types';
import {
  beginUavNavigation,
  currentFrame,
  detailsPanel,
  deviceList,
  draftChip,
  expectVisibleInFrame,
  fetchDevices,
  fetchFrames,
  fetchJson,
  fetchTaskTypes,
  getCanvasBox,
  getDevice,
  getTask,
  pickMap2Target,
  submitMoveToFromForm,
  switchFrame,
  taskDetails,
  waitSynced,
} from '../e2e-real/support/workbench';

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const INITIAL_PATHS = [
  '/api/v1/frames',
  '/api/v1/devices',
  '/api/v1/task-types',
  '/api/v1/tasks',
] as const;

interface BrowserSecurity {
  protocol: string;
  isSecureContext: boolean;
  randomUuid: string;
  getRandomValues: string;
  userAgent: string;
}

interface SubmittedUiTask {
  requestBody: SubmitTaskRequest;
  taskInfo: TaskInfo;
  status: number;
}

function writeReport(payload: unknown): void {
  const reportPath = process.env.PHASE8_E2E_REPORT;
  if (reportPath === undefined || reportPath.length === 0) {
    throw new Error('PHASE8_E2E_REPORT is required');
  }
  mkdirSync(dirname(reportPath), { recursive: true });
  const temporary = `${reportPath}.${process.pid}.tmp`;
  writeFileSync(temporary, `${JSON.stringify(payload, null, 2)}\n`, 'utf8');
  renameSync(temporary, reportPath);
}

function isReadyFrame(payload: string): boolean {
  const parsed: unknown = JSON.parse(payload);
  return (
    typeof parsed === 'object' && parsed !== null && (parsed as { type?: unknown }).type === 'ready'
  );
}

async function waitTaskStatus(
  page: Page,
  taskId: string,
  status: TaskStatus,
  options: { reason?: string; timeout?: number } = {},
): Promise<TaskInfo> {
  await expect
    .poll(
      async () => {
        const task = await getTask(page, taskId);
        return options.reason === undefined
          ? task.summary.status
          : `${task.summary.status}:${task.summary.reason ?? ''}`;
      },
      { timeout: options.timeout ?? 30_000 },
    )
    .toBe(options.reason === undefined ? status : `${status}:${options.reason}`);
  return getTask(page, taskId);
}

async function waitResourceState(
  page: Page,
  deviceId: string,
  expected: Partial<Resource>,
  timeout = 30_000,
): Promise<Device> {
  await expect
    .poll(async () => (await getDevice(page, deviceId)).resource, { timeout })
    .toMatchObject(expected);
  return getDevice(page, deviceId);
}

async function submitExactUiTarget(
  page: Page,
  x: number,
  y: number,
  speedMps: number,
): Promise<SubmittedUiTask> {
  await beginUavNavigation(page);
  const stage = await getCanvasBox(page);
  await page.mouse.click(stage.x + stage.width / 2, stage.y + stage.height / 2);
  await expect(draftChip(page)).toBeVisible();
  const xInput = page.getByLabel('目标 X (m)');
  const yInput = page.getByLabel('目标 Y (m)');
  await xInput.fill(String(x));
  await xInput.blur();
  await yInput.fill(String(y));
  await yInput.blur();
  await expect(draftChip(page)).toContainText(
    `预览 map2 (${x.toFixed(2)}, ${y.toFixed(2)}, 0.00) m`,
  );
  await page.getByLabel('速度 (m/s)').fill(String(speedMps));
  return submitMoveToFromForm(page);
}

test('A8-03 to A8-06 delivered bundle browser flow', async ({ page }) => {
  test.setTimeout(300_000);
  const accessMode = process.env.PHASE8_ACCESS_MODE;
  if (accessMode !== 'local' && accessMode !== 'lan') {
    throw new Error('PHASE8_ACCESS_MODE must be local or lan');
  }
  const configuredUrl = process.env.GATEWAY_URL;
  if (configuredUrl === undefined || configuredUrl.length === 0) {
    throw new Error('GATEWAY_URL is required');
  }
  const expectedOrigin = new URL(configuredUrl).origin;
  const expectedWebSocketOrigin = expectedOrigin.replace(/^http/, 'ws');

  let readyOrder: number | null = null;
  const initialOrder: string[] = [];
  const seenInitialPaths = new Set<string>();
  const externalRequests = new Set<string>();
  let taskPostCount = 0;

  page.on('websocket', (socket) => {
    const socketOrigin = new URL(socket.url()).origin;
    if (socketOrigin !== expectedWebSocketOrigin) {
      externalRequests.add(socket.url());
    }
    socket.on('framereceived', (frame) => {
      if (typeof frame.payload !== 'string' || readyOrder !== null) {
        return;
      }
      try {
        if (isReadyFrame(frame.payload)) {
          readyOrder = initialOrder.length;
          initialOrder.push('ws:ready');
        }
      } catch {
        // Non-JSON frames are outside the Gateway protocol and cannot satisfy ready.
      }
    });
  });
  page.on('response', (response) => {
    if (response.request().method() !== 'GET') {
      return;
    }
    const pathname = new URL(response.url()).pathname;
    if (
      (INITIAL_PATHS as readonly string[]).includes(pathname) &&
      !seenInitialPaths.has(pathname)
    ) {
      seenInitialPaths.add(pathname);
      initialOrder.push(`http:${pathname}`);
    }
  });
  page.on('request', (request) => {
    const requestUrl = new URL(request.url());
    if (
      (requestUrl.protocol === 'http:' || requestUrl.protocol === 'https:') &&
      requestUrl.origin !== expectedOrigin
    ) {
      externalRequests.add(request.url());
    }
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/v1/tasks') {
      taskPostCount += 1;
    }
  });

  await page.goto('/');
  await waitSynced(page);
  await expect.poll(() => seenInitialPaths.size).toBe(INITIAL_PATHS.length);
  expect(readyOrder).not.toBeNull();
  for (const pathname of INITIAL_PATHS) {
    expect(initialOrder.indexOf(`http:${pathname}`)).toBeGreaterThan(readyOrder ?? -1);
  }

  const browserSecurity = await page.evaluate<BrowserSecurity>(() => ({
    protocol: window.location.protocol,
    isSecureContext: window.isSecureContext,
    randomUuid: typeof globalThis.crypto.randomUUID,
    getRandomValues: typeof globalThis.crypto.getRandomValues,
    userAgent: navigator.userAgent,
  }));
  expect(browserSecurity.getRandomValues).toBe('function');
  if (accessMode === 'local') {
    expect(browserSecurity.isSecureContext).toBe(true);
    expect(browserSecurity.randomUuid).toBe('function');
  } else if (browserSecurity.protocol === 'http:') {
    expect(browserSecurity.isSecureContext).toBe(false);
    expect(browserSecurity.randomUuid).toBe('undefined');
  }

  const frames = await fetchFrames(page);
  expect(frames.default_frame).toBe('map1');
  expect(frames.transforms).toHaveLength(1);
  expect(frames.transforms[0]).toMatchObject({
    parent: 'map1',
    child: 'map2',
    translation: { x: 100, y: 20, z: 5 },
  });
  const devices = await fetchDevices(page);
  expect(devices.devices.map((device) => device.device_id).sort()).toEqual(
    ['DOG-001', 'ROBOT-001', 'UAV-001'].sort(),
  );
  for (const device of devices.devices) {
    expect(device.state?.connected).toBe(true);
    expect(device.resource).toEqual({ status: 'FREE' });
  }
  const initialUav = devices.devices.find((device) => device.device_id === 'UAV-001');
  if (initialUav === undefined) {
    throw new Error('UAV-001 is missing from the delivered site');
  }
  expect(initialUav.supported_actions).toEqual(['navigation/navigate']);
  expect(initialUav.state?.pose?.position.local).toMatchObject({
    frame_id: 'map2',
    x: 10,
    y: 5,
    z: 0,
  });
  const initialDog = devices.devices.find((device) => device.device_id === 'DOG-001');
  expect(initialDog?.supported_actions).toEqual([]);
  const taskTypes: TaskTypesResponse = await fetchTaskTypes(page);
  expect(taskTypes.types.map((entry) => entry.task_type)).toContain('move_to');

  await expect(deviceList(page).getByRole('button')).toHaveCount(3);
  await expect(currentFrame(page)).toHaveText('map1');
  await expectVisibleInFrame(page, 2, 1);
  await expect(deviceList(page).getByText(/map1 \(95\.00, 30\.00, 5\.00\) m/)).toBeVisible();

  await switchFrame(page, 'map2');
  await expectVisibleInFrame(page, 2, 1);
  await switchFrame(page, 'map3');
  await expectVisibleInFrame(page, 1, 2);
  await deviceList(page)
    .getByRole('button', { name: /DOG-001/ })
    .click();
  await expect(
    detailsPanel(page).getByText('任务入口不可用：设备不支持 navigation/navigate'),
  ).toBeVisible();
  await expect(detailsPanel(page).getByRole('button', { name: '开始导航' })).toHaveCount(0);

  await switchFrame(page, 'map1');
  await deviceList(page)
    .getByRole('button', { name: /UAV-001/ })
    .click();
  await expect(detailsPanel(page).getByText('map1 (95.00, 30.00, 5.00) m')).toBeVisible();

  await beginUavNavigation(page);
  const pick = await pickMap2Target(page, 20, 35);
  expect(pick.world.frame).toBe('map2');
  expect(pick.pixelErrorX).toBeLessThanOrEqual(0.51);
  expect(pick.pixelErrorY).toBeLessThanOrEqual(0.51);
  await expect(draftChip(page)).toContainText('预览 map2 (20.00, 35.00, 0.00) m');
  await page.getByLabel('速度 (m/s)').fill('1');
  const successSubmit = await submitMoveToFromForm(page);
  expect(successSubmit.status).toBe(202);
  expect(successSubmit.requestBody.request_id).toMatch(UUID_V4);
  expect(successSubmit.requestBody).toMatchObject({
    task_type: 'move_to',
    params: {
      device_id: 'UAV-001',
      target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
      speed_mps: 1,
    },
  });
  const successTaskId = successSubmit.taskInfo.summary.task_id;
  await expect(taskDetails(page)).toBeVisible();
  await waitTaskStatus(page, successTaskId, 'RUNNING');
  await waitResourceState(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: successTaskId,
    ref_count: 1,
  });
  await expect(taskDetails(page).getByText(/剩余距离：/)).toBeVisible();
  await expect
    .poll(async () => (await getDevice(page, 'UAV-001')).state?.pose?.position.local?.x ?? 0)
    .toBeGreaterThan(10.01);
  const finalSuccess = await waitTaskStatus(page, successTaskId, 'SUCCEEDED', {
    timeout: 50_000,
  });
  expect(finalSuccess.result).toMatchObject({
    final_position: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
    remaining_distance_m: 0,
  });
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await waitResourceState(page, 'UAV-001', { status: 'FREE' });
  await switchFrame(page, 'map1');
  await expect(taskDetails(page).getByText('map1 (65.00, 40.00, 5.00) m')).toBeVisible();

  const cancelSubmit = await submitExactUiTarget(page, 45, 35, 0.5);
  expect(cancelSubmit.status).toBe(202);
  expect(cancelSubmit.requestBody.request_id).toMatch(UUID_V4);
  const cancelTaskId = cancelSubmit.taskInfo.summary.task_id;
  await waitTaskStatus(page, cancelTaskId, 'RUNNING');
  await waitResourceState(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: cancelTaskId,
    ref_count: 1,
  });
  await expect
    .poll(async () => (await getDevice(page, 'UAV-001')).state?.pose?.position.local?.x ?? 0)
    .toBeGreaterThan(20.01);

  const conflictRequest: SubmitTaskRequest = {
    request_id: randomUUID(),
    task_type: 'move_to',
    params: {
      device_id: 'UAV-001',
      target: { local: { frame_id: 'map2', x: 46, y: 35, z: 0 } },
      speed_mps: 1,
    },
  };
  const conflictResponse = await fetchJson<TaskInfo>(page, '/api/v1/tasks', {
    method: 'POST',
    body: conflictRequest,
  });
  expect(conflictResponse.status).toBe(202);
  const conflictTaskId = conflictResponse.body.summary.task_id;
  await waitTaskStatus(page, conflictTaskId, 'FAILED', {
    reason: 'DEVICE_BUSY',
    timeout: 20_000,
  });
  expect((await getTask(page, cancelTaskId)).summary.status).toBe('RUNNING');
  await waitResourceState(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: cancelTaskId,
    ref_count: 1,
  });

  const cancelResponsePromise = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST' &&
      new URL(response.url()).pathname === `/api/v1/tasks/${cancelTaskId}/cancel`,
  );
  await taskDetails(page).getByRole('button', { name: '取消任务' }).click();
  const cancelResponse = await cancelResponsePromise;
  expect(cancelResponse.status()).toBe(200);
  const canceledTask = await waitTaskStatus(page, cancelTaskId, 'CANCELED', {
    timeout: 20_000,
  });
  expect(canceledTask.summary.status).toBe('CANCELED');
  await waitResourceState(page, 'UAV-001', { status: 'FREE' });

  const reuseSubmit = await submitExactUiTarget(page, 30, 35, 1);
  expect(reuseSubmit.status).toBe(202);
  expect(reuseSubmit.requestBody.request_id).toMatch(UUID_V4);
  const reuseTaskId = reuseSubmit.taskInfo.summary.task_id;
  await waitTaskStatus(page, reuseTaskId, 'RUNNING');
  await waitResourceState(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: reuseTaskId,
    ref_count: 1,
  });
  await waitTaskStatus(page, reuseTaskId, 'SUCCEEDED', { timeout: 30_000 });
  await waitResourceState(page, 'UAV-001', { status: 'FREE' });

  let blockSockets = true;
  let blockedAttempts = 0;
  const activeRoutes: WebSocketRoute[] = [];
  await page.routeWebSocket(
    (url) => url.pathname === '/api/v1/events',
    async (socket) => {
      if (blockSockets) {
        blockedAttempts += 1;
        await socket.close({ code: 1011, reason: 'p8-05-acceptance-blocked' });
        return;
      }
      socket.connectToServer();
      activeRoutes.push(socket);
    },
  );

  const reconnectSubmit = await submitExactUiTarget(page, 50, 35, 1);
  expect(reconnectSubmit.status).toBe(202);
  expect(reconnectSubmit.requestBody.request_id).toMatch(UUID_V4);
  const reconnectTaskId = reconnectSubmit.taskInfo.summary.task_id;
  await waitTaskStatus(page, reconnectTaskId, 'RUNNING');
  await waitResourceState(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: reconnectTaskId,
    ref_count: 1,
  });
  await expect(taskDetails(page).getByText(/剩余距离：/)).toBeVisible();
  await expect
    .poll(async () => (await getDevice(page, 'UAV-001')).state?.pose?.position.local?.x ?? 0)
    .toBeGreaterThan(30.01);

  const postsBeforeReload = taskPostCount;
  await page.reload();
  await expect(page.getByTestId('connection-status')).toHaveText('未同步（只读）');
  await expect.poll(() => blockedAttempts).toBeGreaterThanOrEqual(1);
  await waitTaskStatus(page, reconnectTaskId, 'SUCCEEDED', { timeout: 45_000 });
  await waitResourceState(page, 'UAV-001', { status: 'FREE' });
  await expect(page.getByTestId('connection-status')).toHaveText('未同步（只读）');

  blockSockets = false;
  await waitSynced(page);
  const reconnectedTaskCard = page
    .locator('section[aria-label="最近任务"]')
    .getByRole('button', { name: new RegExp(reconnectTaskId) });
  await expect(reconnectedTaskCard).toContainText('SUCCEEDED');
  await reconnectedTaskCard.click();
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await expect(taskDetails(page).getByText('最终位置：map2 (50.00, 35.00, 0.00) m')).toBeVisible();
  expect(taskPostCount).toBe(postsBeforeReload);
  expect(activeRoutes.length).toBeGreaterThanOrEqual(1);
  expect([...externalRequests]).toEqual([]);

  writeReport({
    scenario: 'delivered_bundle_browser_flow',
    access_mode: accessMode,
    browser_security: browserSecurity,
    initial_sync: {
      ready_first: true,
      order: initialOrder,
    },
    frames: {
      default_frame: frames.default_frame,
      transform_count: frames.transforms.length,
    },
    devices: devices.devices.map((device) => ({
      device_id: device.device_id,
      connected: device.state?.connected ?? false,
      supported_actions: device.supported_actions,
      resource_status: device.resource.status,
    })),
    views: {
      map1: { visible: 2, hidden: 1 },
      map2: { visible: 2, hidden: 1 },
      map3: { visible: 1, hidden: 2 },
    },
    tasks: {
      success: {
        task_id: successTaskId,
        request_id: successSubmit.requestBody.request_id,
        final_status: finalSuccess.summary.status,
      },
      cancel: {
        task_id: cancelTaskId,
        request_id: cancelSubmit.requestBody.request_id,
        final_status: canceledTask.summary.status,
        conflict: {
          task_id: conflictTaskId,
          request_id: conflictRequest.request_id,
        },
      },
      reuse: {
        task_id: reuseTaskId,
        request_id: reuseSubmit.requestBody.request_id,
        final_status: 'SUCCEEDED',
      },
      reconnect: {
        task_id: reconnectTaskId,
        request_id: reconnectSubmit.requestBody.request_id,
        final_status: 'SUCCEEDED',
      },
    },
    expected_enqueues: 4,
    expected_registered_submissions: 5,
    task_post_count: taskPostCount,
    external_requests: [...externalRequests],
    reconnect: {
      blocked_attempts: blockedAttempts,
      posts_after_reload: taskPostCount - postsBeforeReload,
      recovered: true,
    },
  });
});
