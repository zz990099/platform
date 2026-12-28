import { expect, test, type WebSocketRoute } from '@playwright/test';

import {
  readMarker,
  sendCommand,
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

test('W08 completes while page WebSocket is down and reloads a running task by snapshot', async ({
  page,
}) => {
  test.setTimeout(120_000);
  let blockSockets = false;
  const socketState: { active: WebSocketRoute | null } = { active: null };
  let blockedAttempts = 0;
  await page.routeWebSocket(
    (url) => url.pathname === '/api/v1/events',
    async (socket) => {
      if (blockSockets) {
        blockedAttempts += 1;
        await socket.close({ code: 1011, reason: 'p6-08-blocked' });
        return;
      }
      socket.connectToServer();
      socketState.active = socket;
    },
  );

  await page.goto('/');
  await waitSynced(page);

  const first = await submitUavTarget(page, { x: 20, y: 35, speedMps: 1 });
  const firstTaskId = first.submit.taskInfo.summary.task_id;
  await waitForMarker(`enqueued-${firstTaskId}.json`);
  writeSignal(`start-${firstTaskId}.json`, { task_id: firstTaskId });
  await waitForMarker(`started-${firstTaskId}.json`);
  await sendCommand({ op: 'advance', seconds: 5 });
  await expect(taskDetails(page).getByText('剩余距离：26.62 m')).toBeVisible();

  blockSockets = true;
  const activeSocket = socketState.active;
  if (activeSocket === null) {
    throw new Error('active browser WebSocket route is missing');
  }
  await activeSocket.close({ code: 1011, reason: 'p6-08-page-disconnect' });
  socketState.active = null;
  await expect(page.getByTestId('connection-status')).toHaveText('未同步（只读）');

  await sendCommand({ op: 'advance', seconds: 27 });
  await waitForMarker(`finished-${firstTaskId}.json`);
  expect(readMarker<{ status: string }>(`finished-${firstTaskId}.json`).status).toBe('SUCCEEDED');
  const disconnectedTask = await waitForTaskStatus(page, firstTaskId, 'SUCCEEDED');
  expect(disconnectedTask.result).toMatchObject({
    final_position: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
  });
  await waitForResource(page, 'UAV-001', { status: 'FREE' });
  await expect(page.getByTestId('connection-status')).toHaveText('未同步（只读）');

  blockSockets = false;
  await waitSynced(page);
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await expect(taskDetails(page).getByText('最终位置：map2 (20.00, 35.00, 0.00) m')).toBeVisible();

  const second = await submitUavTarget(page, {
    x: 20,
    y: 60,
    speedMps: 1,
    fit: { minX: -10, maxX: 20, minY: 35, maxY: 90 },
  });
  const secondTaskId = second.submit.taskInfo.summary.task_id;
  expect(readMarker<{ count: number }>('enqueue-count.json').count).toBe(2);
  writeSignal(`start-${secondTaskId}.json`, { task_id: secondTaskId });
  await waitForMarker(`started-${secondTaskId}.json`);
  await sendCommand({ op: 'advance', seconds: 5 });
  await expect(taskDetails(page).getByText('剩余距离：20.00 m')).toBeVisible();

  await page.reload();
  await waitSynced(page);
  const taskBar = page.locator('section[aria-label="最近任务"]');
  const taskCard = taskBar.getByRole('button', {
    name: new RegExp(secondTaskId),
  });
  await expect(taskCard).toContainText('RUNNING');
  await taskCard.click();
  await expect(taskDetails(page).getByText('RUNNING', { exact: true })).toBeVisible();
  await expect(taskDetails(page).getByText('目标（原始）')).toBeVisible();
  expect(readMarker<{ count: number }>('enqueue-count.json').count).toBe(2);

  await sendCommand({ op: 'advance', seconds: 20 });
  await waitForMarker(`finished-${secondTaskId}.json`);
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  const finalTask = await getTask(page, secondTaskId);
  expect(finalTask.summary.status).toBe('SUCCEEDED');
  expect(finalTask.result).toMatchObject({
    final_position: { local: { frame_id: 'map2', x: 20, y: 60, z: 0 } },
  });
  const finalDevice = await waitForResource(page, 'UAV-001', { status: 'FREE' });
  expect((await getDevice(page, 'UAV-001')).resource).toEqual(finalDevice.resource);

  writeE2eReport({
    scenario: 'reconnect',
    tasks: {
      complete_while_disconnected: firstTaskId,
      reload_while_running: secondTaskId,
    },
    blocked_reconnect_attempts: blockedAttempts,
    enqueue_count: 2,
    final_status: finalTask.summary.status,
    final_result: finalTask.result,
    final_resource_status: finalDevice.resource.status,
  });
});
