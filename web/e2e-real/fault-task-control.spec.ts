import { existsSync } from 'node:fs';

import { expect, test } from '@playwright/test';

import type { TaskInfo } from '../src/api/types';
import {
  readMarker,
  sendCommand,
  signalPath,
  waitForMarker,
  writeE2eReport,
  writeSignal,
} from './support/control';
import {
  getDevice,
  getTask,
  submitUavTarget,
  taskDetails,
  waitForResource,
  waitForTaskStatus,
  waitSynced,
} from './support/workbench';

// Tag values match tests/support/task_control_scenarios.py:
// 5=SUBMIT_UNKNOWN, 9=RESULT_TIMEOUT_RUNNING, 12=DROP_TERMINAL_EVENT,
// 18=CANCEL_DENIED_ACTIVE; speed = 0.1 + tag * 0.01.
const SPEED_SUBMIT_UNKNOWN = 0.15;
const SPEED_RESULT_TIMEOUT = 0.19;
const SPEED_DROP_TERMINAL = 0.22;
const SPEED_CANCEL_DENIED = 0.28;

const MOVED_FIT = { minX: -10, maxX: 20, minY: 35, maxY: 90 };
const CANCEL_FIT = { minX: -10, maxX: 20, minY: 60, maxY: 90 };

test('P6-09 W05/W09/W10 fault Task Control unknown, result timeout, cancel denied, and dropped terminal', async ({
  page,
}) => {
  test.setTimeout(150_000);
  let refreshResultPosts = 0;
  page.on('request', (request) => {
    if (
      request.method() === 'POST' &&
      new URL(request.url()).pathname.endsWith('/refresh-result')
    ) {
      refreshResultPosts += 1;
    }
  });

  await page.goto('/');
  await waitSynced(page);

  const unknown = await submitUavTarget(page, {
    x: 20,
    y: 35,
    speedMps: SPEED_SUBMIT_UNKNOWN,
  });
  const unknownTaskId = unknown.submit.taskInfo.summary.task_id;
  await waitForMarker(`enqueued-${unknownTaskId}.json`);
  await expect(
    taskDetails(page).getByText('提交结果未知：任务可能已执行，页面仅展示原记录'),
  ).toBeVisible();
  await expect(taskDetails(page).getByRole('button', { name: '取消任务' })).toHaveCount(0);
  await expect(taskDetails(page).getByRole('button', { name: '重新获取结果' })).toHaveCount(0);
  const unknownInfo = await waitForTaskStatus(page, unknownTaskId, 'UNKNOWN', 'SUBMISSION_UNKNOWN');
  expect(unknownInfo.summary.finished_at).toBeUndefined();
  await waitForResource(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: unknownTaskId,
    ref_count: 1,
  });
  writeSignal(`start-${unknownTaskId}.json`, { task_id: unknownTaskId });
  await waitForMarker(`started-${unknownTaskId}.json`);
  // sqrt(1000) m at 0.15 m/s = 210.82 s; advance beyond the full duration.
  await sendCommand({ op: 'advance', seconds: 211 });
  await waitForMarker(`finished-${unknownTaskId}.json`);
  await waitForResource(page, 'UAV-001', { status: 'FREE' });
  await waitForTaskStatus(page, unknownTaskId, 'UNKNOWN', 'SUBMISSION_UNKNOWN');
  expect(readMarker<{ count: number }>('enqueue-count.json').count).toBe(1);

  const timeoutTask = await submitUavTarget(page, {
    x: 20,
    y: 60,
    speedMps: SPEED_RESULT_TIMEOUT,
    fit: MOVED_FIT,
  });
  const timeoutTaskId = timeoutTask.submit.taskInfo.summary.task_id;
  await waitForMarker(`enqueued-${timeoutTaskId}.json`);
  writeSignal(`start-${timeoutTaskId}.json`, { task_id: timeoutTaskId });
  await waitForMarker(`started-${timeoutTaskId}.json`);
  await waitForTaskStatus(page, timeoutTaskId, 'RUNNING', 'RESULT_TIMEOUT');
  await expect(taskDetails(page).getByText('结果等待超时，可显式重新获取结果')).toBeVisible();
  await waitForMarker(`result-call-${timeoutTaskId}-1.json`);
  expect(existsSync(signalPath(`result-call-${timeoutTaskId}-2.json`))).toBe(false);

  const refreshPostsBeforeReads = refreshResultPosts;
  const tasksRefresh = page.waitForResponse(
    (response) =>
      response.request().method() === 'GET' && new URL(response.url()).pathname === '/api/v1/tasks',
  );
  await page.getByRole('button', { name: '刷新快照' }).click();
  await tasksRefresh;
  await getTask(page, timeoutTaskId);
  await getDevice(page, 'UAV-001');
  expect(refreshResultPosts).toBe(refreshPostsBeforeReads);
  expect(existsSync(signalPath(`result-call-${timeoutTaskId}-2.json`))).toBe(false);

  const refreshStatuses = await page.evaluate(async (taskId) => {
    const call = () =>
      fetch(`/api/v1/tasks/${taskId}/refresh-result`, {
        method: 'POST',
        headers: { Accept: 'application/json' },
      });
    const responses = await Promise.all([call(), call()]);
    return responses.map((response) => response.status);
  }, timeoutTaskId);
  expect(refreshStatuses).toEqual([200, 200]);
  expect(refreshResultPosts).toBe(refreshPostsBeforeReads + 2);
  await waitForMarker(`result-call-${timeoutTaskId}-2.json`);
  expect(existsSync(signalPath(`result-call-${timeoutTaskId}-3.json`))).toBe(false);

  // 25 m at 0.19 m/s = 131.58 s.
  await sendCommand({ op: 'advance', seconds: 132 });
  await waitForTaskStatus(page, timeoutTaskId, 'SUCCEEDED');
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await waitForResource(page, 'UAV-001', { status: 'FREE' });

  const cancelTask = await submitUavTarget(page, {
    x: 20,
    y: 85,
    speedMps: SPEED_CANCEL_DENIED,
    fit: CANCEL_FIT,
  });
  const cancelTaskId = cancelTask.submit.taskInfo.summary.task_id;
  await waitForMarker(`enqueued-${cancelTaskId}.json`);
  writeSignal(`start-${cancelTaskId}.json`, { task_id: cancelTaskId });
  await waitForMarker(`started-${cancelTaskId}.json`);
  await expect(taskDetails(page).getByText('RUNNING', { exact: true })).toBeVisible();

  const firstCancel = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST' &&
      new URL(response.url()).pathname === `/api/v1/tasks/${cancelTaskId}/cancel`,
  );
  await taskDetails(page).getByRole('button', { name: '取消任务' }).click();
  const firstCancelResponse = await firstCancel;
  expect(firstCancelResponse.status()).toBe(200);
  const firstCancelBody: unknown = await firstCancelResponse.json();
  expect((firstCancelBody as TaskInfo).summary.status).toBe('CANCELING');
  await waitForMarker('reach-tc-cancel-denied-18.json');
  await waitForTaskStatus(page, cancelTaskId, 'RUNNING');
  await expect(taskDetails(page).getByText('RUNNING', { exact: true })).toBeVisible();
  await expect(taskDetails(page).getByRole('button', { name: '取消任务' })).toBeEnabled();

  const secondCancel = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST' &&
      new URL(response.url()).pathname === `/api/v1/tasks/${cancelTaskId}/cancel`,
  );
  await taskDetails(page).getByRole('button', { name: '取消任务' }).click();
  expect((await secondCancel).status()).toBe(200);
  await waitForMarker(`stop-requested-${cancelTaskId}.json`);
  writeSignal(`release-stop-${cancelTaskId}.json`, { task_id: cancelTaskId });
  await sendCommand({ op: 'wake' });
  await waitForTaskStatus(page, cancelTaskId, 'CANCELED');
  await waitForResource(page, 'UAV-001', { status: 'FREE' });

  const droppedTask = await submitUavTarget(page, {
    x: 20,
    y: 85,
    speedMps: SPEED_DROP_TERMINAL,
    fit: CANCEL_FIT,
  });
  const droppedTaskId = droppedTask.submit.taskInfo.summary.task_id;
  await waitForMarker(`enqueued-${droppedTaskId}.json`);
  writeSignal(`start-${droppedTaskId}.json`, { task_id: droppedTaskId });
  await waitForMarker(`started-${droppedTaskId}.json`);
  const refreshPostsBeforeDrop = refreshResultPosts;
  // 25 m at 0.22 m/s = 113.64 s.
  await sendCommand({ op: 'advance', seconds: 115 });
  await waitForMarker(`finished-${droppedTaskId}.json`);
  await waitForMarker('reach-tc-dropped-terminal-12.json');
  await waitForResource(page, 'UAV-001', { status: 'FREE' });

  const droppedRefresh = page.waitForResponse(
    (response) =>
      response.request().method() === 'GET' && new URL(response.url()).pathname === '/api/v1/tasks',
  );
  await page.getByRole('button', { name: '刷新快照' }).click();
  await droppedRefresh;
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  expect(refreshResultPosts).toBe(refreshPostsBeforeDrop);
  const droppedInfo = await getTask(page, droppedTaskId);
  expect(droppedInfo.summary.status).toBe('SUCCEEDED');
  expect(readMarker<{ count: number }>('enqueue-count.json').count).toBe(4);

  writeE2eReport({
    scenario: 'task_control_faults',
    tasks: {
      submit_unknown: unknownTaskId,
      result_timeout: timeoutTaskId,
      cancel_denied: cancelTaskId,
      dropped_terminal: droppedTaskId,
    },
    refresh_result_posts: refreshResultPosts,
    final_resource_status: 'FREE',
  });
});
