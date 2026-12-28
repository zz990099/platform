import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';

import { expect, test } from '@playwright/test';

import type { SubmitTaskRequest, TaskInfo } from '../src/api/types';
import {
  readMarker,
  sendCommand,
  signalPath,
  waitForMarker,
  writeE2eReport,
  writeSignal,
} from './support/control';
import {
  beginUavNavigation,
  deviceList,
  fetchJson,
  getDevice,
  pickMap2Target,
  submitMoveToFromForm,
  submitUavTarget,
  taskDetails,
  waitForResource,
  waitForTaskStatus,
  waitSynced,
} from './support/workbench';

function submitRequest(requestId: string, target: Record<string, unknown>): SubmitTaskRequest {
  return {
    request_id: requestId,
    task_type: 'move_to',
    params: {
      device_id: 'UAV-001',
      target: { local: { frame_id: 'map2', ...target } },
      speed_mps: 1,
    },
  };
}

test('P6-09 W04/W07/W10 real-site HTTP receipt truncation, stop-unconfirmed cleanup, and post-authorization frame recheck', async ({
  page,
}) => {
  test.setTimeout(150_000);
  await page.goto('/');
  await waitSynced(page);

  let postAttempts = 0;
  let originalRequest: SubmitTaskRequest | null = null;
  let verifiedRequest: SubmitTaskRequest | null = null;
  let upstreamTaskId: string | null = null;
  let upstreamStatus: number | null = null;
  await page.route('**/api/v1/tasks', async (route) => {
    if (route.request().method() !== 'POST') {
      await route.continue();
      return;
    }
    postAttempts += 1;
    const body = route.request().postDataJSON() as SubmitTaskRequest;
    if (postAttempts === 1) {
      originalRequest = body;
      const upstream = await route.fetch();
      upstreamStatus = upstream.status();
      const raw: unknown = await upstream.json();
      upstreamTaskId = (raw as TaskInfo).summary.task_id;
      await route.abort('failed');
      return;
    }
    if (postAttempts === 2) {
      verifiedRequest = body;
    }
    await route.continue();
  });

  await beginUavNavigation(page);
  await pickMap2Target(page, 20, 35);
  await page.getByLabel('速度 (m/s)').fill('1');
  await page.getByRole('button', { name: '确认发送' }).click();
  await expect(page.getByText('任务提交结果未知，请人工核实')).toBeVisible();
  expect(postAttempts).toBe(1);
  expect(upstreamStatus).toBe(202);
  expect(upstreamTaskId).not.toBeNull();
  const truncatedTaskId = upstreamTaskId as string | null;
  if (truncatedTaskId === null) {
    throw new Error('upstream task id missing');
  }

  await waitForMarker(`enqueued-${truncatedTaskId}.json`);
  await waitForResource(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: truncatedTaskId,
    ref_count: 1,
  });

  const readRefresh = page.waitForResponse(
    (response) =>
      response.request().method() === 'GET' && new URL(response.url()).pathname === '/api/v1/tasks',
  );
  await page.getByRole('button', { name: '刷新快照' }).click();
  await readRefresh;
  expect(postAttempts).toBe(1);

  await page.getByRole('button', { name: '确认同次运行并按原请求核实' }).click();
  await expect(taskDetails(page)).toBeVisible();
  await expect(taskDetails(page).getByText(truncatedTaskId)).toBeVisible();
  expect(postAttempts).toBe(2);
  expect(verifiedRequest).toEqual(originalRequest);

  writeSignal(`start-${truncatedTaskId}.json`, { task_id: truncatedTaskId });
  await waitForMarker(`started-${truncatedTaskId}.json`);
  await sendCommand({ op: 'advance', seconds: 32 });
  await waitForResource(page, 'UAV-001', { status: 'FREE' });
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await expect(deviceList(page).getByRole('button', { name: /UAV-001/ })).toContainText(
    'map2 (20.00, 35.00, 0.00) m',
  );
  await page.unroute('**/api/v1/tasks');

  const conflict = await fetchJson<{ code: string }>(page, '/api/v1/tasks', {
    method: 'POST',
    body: {
      request_id: (originalRequest as SubmitTaskRequest | null)?.request_id ?? randomUUID(),
      task_type: 'move_to',
      params: {
        device_id: 'UAV-001',
        target: { local: { frame_id: 'map2', x: 20, y: 36, z: 0 } },
        speed_mps: 1,
      },
    },
  });
  expect(conflict.status).toBe(409);
  expect(conflict.body.code).toBe('REQUEST_CONFLICT');

  const postAuthFit = { minX: -10, maxX: 20, minY: 35, maxY: 90 };
  const stopTask = await submitUavTarget(page, {
    x: 20,
    y: 60,
    speedMps: 1,
    fit: postAuthFit,
  });
  const stopTaskId = stopTask.submit.taskInfo.summary.task_id;
  await waitForMarker(`enqueued-${stopTaskId}.json`);
  writeSignal(`start-${stopTaskId}.json`, { task_id: stopTaskId });
  await waitForMarker(`started-${stopTaskId}.json`);
  await sendCommand({ op: 'inject-session-failure', device_id: 'UAV-001' });
  await waitForTaskStatus(page, stopTaskId, 'FAILED', 'EXECUTION_ERROR');
  await expect(taskDetails(page).getByText('任务执行失败：EXECUTION_ERROR')).toBeVisible();
  await expect
    .poll(async () => (await getDevice(page, 'UAV-001')).resource)
    .toMatchObject({
      status: 'OCCUPIED',
      owner_task_id: stopTaskId,
      ref_count: 1,
    });

  const competitor = await fetchJson<TaskInfo>(page, '/api/v1/tasks', {
    method: 'POST',
    body: submitRequest(randomUUID(), { x: 20, y: 60, z: 0 }),
  });
  expect(competitor.status).toBe(202);
  const competitorTaskId = competitor.body.summary.task_id;
  await waitForTaskStatus(page, competitorTaskId, 'FAILED', 'DEVICE_BUSY');
  expect(readMarker<{ count: number }>('enqueue-count.json').count).toBe(2);
  await expect(page.getByRole('button', { name: /释放/ })).toHaveCount(0);

  const confirmed = await sendCommand({ op: 'confirm-stopped', device_id: 'UAV-001' });
  const resolution = confirmed.result as {
    pending_before: { task_id: string }[];
    resolutions: { resolution: string }[];
  };
  expect(resolution.pending_before.some((item) => item.task_id === stopTaskId)).toBe(true);
  expect(resolution.resolutions.some((item) => item.resolution === 'RELEASED')).toBe(true);
  await waitForResource(page, 'UAV-001', { status: 'FREE' });

  const recoveredTask = await submitUavTarget(page, {
    x: 20,
    y: 60,
    speedMps: 1,
    fit: { minX: -10, maxX: 20, minY: 35, maxY: 90 },
  });
  const recoveredTaskId = recoveredTask.submit.taskInfo.summary.task_id;
  await waitForMarker(`enqueued-${recoveredTaskId}.json`);
  expect(readMarker<{ count: number }>('enqueue-count.json').count).toBe(3);
  writeSignal(`start-${recoveredTaskId}.json`, { task_id: recoveredTaskId });
  await waitForMarker(`started-${recoveredTaskId}.json`);
  await sendCommand({ op: 'advance', seconds: 25 });
  await waitForTaskStatus(page, recoveredTaskId, 'SUCCEEDED');
  await waitForResource(page, 'UAV-001', { status: 'FREE' });
  await expect(deviceList(page).getByRole('button', { name: /UAV-001/ })).toContainText(
    'map2 (20.00, 60.00, 0.00) m',
  );

  await beginUavNavigation(page);
  await pickMap2Target(page, 10, 75, {
    minX: -10,
    maxX: 20,
    minY: 60,
    maxY: 90,
  });
  await page.getByLabel('速度 (m/s)').fill('1');
  await sendCommand({ op: 'arm-navigation-hold' });
  const frameTask = await submitMoveToFromForm(page);
  const frameTaskId = frameTask.taskInfo.summary.task_id;
  await waitForMarker('navigation-held.json');
  const held = readMarker<{ task_id: string }>('navigation-held.json');
  expect(held.task_id).toBe(frameTaskId);
  await sendCommand({
    op: 'set-pose',
    device_id: 'UAV-001',
    frame_id: 'map1',
    x: 10,
    y: 10,
    z: 0,
    yaw_deg: 0,
  });
  writeSignal('release-navigation.json', {});
  await waitForTaskStatus(page, frameTaskId, 'FAILED', 'UNSUPPORTED_FRAME');
  await expect(taskDetails(page).getByText('任务执行失败：UNSUPPORTED_FRAME')).toBeVisible();
  await waitForResource(page, 'UAV-001', { status: 'FREE' });
  expect(existsSync(signalPath(`enqueued-${frameTaskId}.json`))).toBe(false);

  writeE2eReport({
    scenario: 'normal_faults',
    truncated_http: {
      task_id: truncatedTaskId,
      request_id: (originalRequest as SubmitTaskRequest | null)?.request_id ?? null,
      post_attempts: postAttempts,
      upstream_status: upstreamStatus,
      conflict_status: conflict.status,
    },
    stop_unconfirmed: {
      task_id: stopTaskId,
      competitor_task_id: competitorTaskId,
      recovered_task_id: recoveredTaskId,
      confirm_result: resolution,
    },
    post_auth_frame: {
      task_id: frameTaskId,
      enqueued: false,
      final_resource: 'FREE',
    },
  });
});
