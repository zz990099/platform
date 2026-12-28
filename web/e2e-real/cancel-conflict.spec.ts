import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';

import { expect, test, type Page } from '@playwright/test';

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
  type FitBounds,
  fetchJson,
  getTask,
  submitUavTarget,
  taskDetails,
  waitForResource,
  waitForTaskStatus,
  waitSynced,
} from './support/workbench';

const UAV_TARGET = { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } } as const;

async function submitAndWaitEnqueued(
  page: Page,
  target: { x: number; y: number },
  fit?: FitBounds,
): Promise<{ taskId: string; request: SubmitTaskRequest; sequence: number }> {
  const { submit } = await submitUavTarget(page, {
    x: target.x,
    y: target.y,
    speedMps: 1,
    fit,
  });
  expect(submit.status).toBe(202);
  const taskId = submit.taskInfo.summary.task_id;
  await waitForMarker(`enqueued-${taskId}.json`);
  const enqueued = readMarker<{ sequence: number; task_id: string }>(`enqueued-${taskId}.json`);
  return {
    taskId,
    request: submit.requestBody,
    sequence: enqueued.sequence,
  };
}

async function startAndWaitRunning(page: Page, taskId: string): Promise<void> {
  writeSignal(`start-${taskId}.json`, { task_id: taskId });
  await waitForMarker(`started-${taskId}.json`);
  await expect(taskDetails(page).getByText('RUNNING', { exact: true })).toBeVisible();
}

async function clickCancelAndWaitAccepted(page: Page, taskId: string): Promise<void> {
  const cancelResponse = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST' &&
      new URL(response.url()).pathname === `/api/v1/tasks/${taskId}/cancel`,
  );
  await taskDetails(page).getByRole('button', { name: '取消任务' }).click();
  const response = await cancelResponse;
  expect(response.status()).toBe(200);
  await waitForTaskStatus(page, taskId, 'CANCELING');
  await waitForMarker(`stop-requested-${taskId}.json`);
}

test('W02/W10 cancellation holds occupancy, conflicts fail without enqueue, and natural completion wins', async ({
  page,
}) => {
  await page.goto('/');
  await waitSynced(page);

  const a = await submitAndWaitEnqueued(page, { x: 20, y: 35 });
  expect(a.sequence).toBe(1);
  await waitForResource(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: a.taskId,
    ref_count: 1,
  });
  await startAndWaitRunning(page, a.taskId);
  await clickCancelAndWaitAccepted(page, a.taskId);
  await expect(taskDetails(page).getByText('CANCELING', { exact: true })).toBeVisible();
  await waitForResource(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: a.taskId,
    ref_count: 1,
  });

  const bRequest: SubmitTaskRequest = {
    request_id: randomUUID(),
    task_type: 'move_to',
    params: {
      device_id: 'UAV-001',
      target: UAV_TARGET,
      speed_mps: 1,
    },
  };
  const bSubmit = await fetchJson<TaskInfo>(page, '/api/v1/tasks', {
    method: 'POST',
    body: bRequest,
  });
  expect(bSubmit.status).toBe(202);
  const bTaskId = bSubmit.body.summary.task_id;
  await waitForTaskStatus(page, bTaskId, 'FAILED', 'DEVICE_BUSY');
  expect(readMarker<{ count: number }>('enqueue-count.json').count).toBe(1);
  await waitForResource(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: a.taskId,
    ref_count: 1,
  });

  writeSignal(`release-stop-${a.taskId}.json`, { task_id: a.taskId });
  await sendCommand({ op: 'wake' });
  await waitForMarker(`finished-${a.taskId}.json`);
  expect(
    readMarker<{ status: string; stop_confirmed: boolean }>(`finished-${a.taskId}.json`),
  ).toMatchObject({
    status: 'CANCELED',
    stop_confirmed: true,
  });
  await waitForTaskStatus(page, a.taskId, 'CANCELED');
  await expect(taskDetails(page).getByText('CANCELED', { exact: true })).toBeVisible();
  await waitForResource(page, 'UAV-001', { status: 'FREE' });

  const c = await submitAndWaitEnqueued(page, { x: 20, y: 35 });
  expect(c.sequence).toBe(2);
  await startAndWaitRunning(page, c.taskId);
  await sendCommand({ op: 'advance', seconds: 32 });
  await waitForMarker(`finished-${c.taskId}.json`);
  expect(readMarker<{ status: string }>(`finished-${c.taskId}.json`).status).toBe('SUCCEEDED');
  await waitForTaskStatus(page, c.taskId, 'SUCCEEDED');
  await waitForResource(page, 'UAV-001', { status: 'FREE' });

  const d = await submitAndWaitEnqueued(
    page,
    { x: 20, y: 60 },
    { minX: -10, maxX: 20, minY: 35, maxY: 90 },
  );
  expect(d.sequence).toBe(3);
  await startAndWaitRunning(page, d.taskId);
  await sendCommand({ op: 'advance', seconds: 5 });
  await expect(taskDetails(page).getByText('剩余距离：20.00 m')).toBeVisible();
  await clickCancelAndWaitAccepted(page, d.taskId);
  expect(existsSync(signalPath(`release-stop-${d.taskId}.json`))).toBe(false);

  await sendCommand({ op: 'advance', seconds: 25 });
  await waitForMarker(`finished-${d.taskId}.json`);
  expect(
    readMarker<{ status: string; stop_confirmed: boolean }>(`finished-${d.taskId}.json`),
  ).toMatchObject({
    status: 'SUCCEEDED',
    stop_confirmed: true,
  });
  const dTask = await waitForTaskStatus(page, d.taskId, 'SUCCEEDED');
  expect(dTask.result).toMatchObject({
    final_position: { local: { frame_id: 'map2', x: 20, y: 60, z: 0 } },
    remaining_distance_m: 0,
  });
  await waitForResource(page, 'UAV-001', { status: 'FREE' });
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  expect((await getTask(page, a.taskId)).summary.status).toBe('CANCELED');
  expect((await getTask(page, bTaskId)).summary).toMatchObject({
    status: 'FAILED',
    reason: 'DEVICE_BUSY',
  });

  writeE2eReport({
    scenario: 'cancel_conflict',
    tasks: {
      a: a.taskId,
      b: bTaskId,
      c: c.taskId,
      d: d.taskId,
    },
    enqueue_count: 3,
    natural_completion_without_stop_release: true,
    final_resource_status: 'FREE',
  });
});
