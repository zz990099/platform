import { expect, test, type Page } from '@playwright/test';

import type { TaskInfo } from '../src/api/types';
import { MockGateway } from './support/mockGateway';

function deviceList(page: Page) {
  return page.locator('section[aria-label="设备列表"]');
}

function deviceDetails(page: Page) {
  return page.locator('section[aria-label="设备详情"]');
}

function taskDetails(page: Page) {
  return page.locator('section[aria-label="任务详情"]');
}

function canvas(page: Page) {
  return page.locator('.canvas-surface canvas').first();
}

async function selectFrame(page: Page, frameId: string): Promise<void> {
  await page.getByLabel('切换视图').selectOption(frameId);
  await expect(page.getByTestId('current-frame')).toHaveText(frameId);
}

async function pickMap2Target(page: Page): Promise<void> {
  await page.getByRole('button', { name: '显示全部' }).click();
  const box = await canvas(page).boundingBox();
  if (box === null) {
    throw new Error('map2 canvas is not visible');
  }
  const scale = Math.min((box.width - 96) / 20, (box.height - 96) / 85, 200);
  const targetU = box.width / 2 + scale * 20;
  const targetV = box.height / 2 - scale * (35 - 47.5);
  await page.mouse.click(box.x + targetU, box.y + targetV);
  await expect(page.locator('.canvas-draft-chip')).toBeVisible();

  const xInput = page.getByLabel('目标 X (m)');
  const yInput = page.getByLabel('目标 Y (m)');
  await xInput.fill('20');
  await xInput.blur();
  await yInput.fill('35');
  await yInput.blur();
  await page.getByLabel('速度 (m/s)').fill('1');
  await expect(page.locator('.canvas-draft-chip')).toContainText(
    '预览 map2 (20.00, 35.00, 0.00) m',
  );
}

function taskInfo(base: TaskInfo, taskId: string, summary: Partial<TaskInfo['summary']>): TaskInfo {
  return {
    ...base,
    summary: {
      ...base.summary,
      task_id: taskId,
      ...summary,
    },
  };
}

test('W02/W07/W09/W10/W11 submits with real pointer, guards double click, tracks and cancels one task', async ({
  page,
}) => {
  const gateway = new MockGateway();
  await gateway.install(page);
  const taskId = '33333333-3333-4333-8333-333333333333';
  const pendingInfo = taskInfo(gateway.pendingTask, taskId, {
    status: 'PENDING',
    revision: '1',
  });
  gateway.submitResponses.push({ status: 202, body: pendingInfo });
  gateway.taskDetails.set(taskId, pendingInfo);

  let releaseSubmit: (() => void) | undefined;
  gateway.submitGate = new Promise<void>((resolve) => {
    releaseSubmit = resolve;
  });

  await page.goto('/');
  await expect(page.getByTestId('connection-status')).toHaveText('已同步');
  await deviceList(page)
    .getByRole('button', { name: /模拟无人机/ })
    .click();
  await page.getByRole('button', { name: '开始导航' }).click();
  await expect(page.getByTestId('current-frame')).toHaveText('map2');
  await pickMap2Target(page);

  const submit = page.getByRole('button', { name: '确认发送' });
  await expect(submit).toBeEnabled();
  try {
    await submit.dblclick({ force: true });
    await expect.poll(() => gateway.submittedRequests.length).toBe(1);
    await expect(submit).toBeDisabled();
  } finally {
    releaseSubmit?.();
    gateway.submitGate = null;
  }

  await expect(taskDetails(page)).toBeVisible();
  await expect(taskDetails(page).getByText('PENDING')).toBeVisible();
  await expect(page.locator('.canvas-draft-chip')).toHaveCount(0);
  expect(gateway.submittedRequests).toHaveLength(1);
  const request = gateway.submittedRequests[0];
  expect(request).toBeDefined();
  if (request === undefined) {
    throw new Error('submit request missing');
  }
  expect(request.request_id).toMatch(
    /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
  );
  expect(request).toMatchObject({
    task_type: 'move_to',
    params: {
      device_id: 'UAV-001',
      target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
      speed_mps: 1,
    },
  });

  const runningInfo = taskInfo(gateway.runningTask, taskId, {
    status: 'RUNNING',
    revision: '2',
    feedback: { remaining_distance_m: 20 },
  });
  gateway.taskDetails.set(taskId, runningInfo);
  gateway.emitTaskState(runningInfo.summary);
  await expect(taskDetails(page).getByText('RUNNING')).toBeVisible();
  await expect(taskDetails(page).getByText('剩余距离：20.00 m')).toBeVisible();

  const refreshInfo = taskInfo(gateway.runningTask, taskId, {
    status: 'RUNNING',
    revision: '3',
    reason: 'RESULT_TIMEOUT',
    feedback: { remaining_distance_m: 20 },
  });
  gateway.refreshResponses.push({ status: 200, body: refreshInfo });
  await taskDetails(page).getByRole('button', { name: '重新获取结果' }).click();
  await expect(taskDetails(page).getByText('结果等待超时，可显式重新获取结果')).toBeVisible();
  expect(gateway.refreshedTaskIds).toEqual([taskId]);

  const cancelInfo = taskInfo(gateway.runningTask, taskId, {
    status: 'CANCELING',
    revision: '4',
    reason: undefined,
    feedback: { remaining_distance_m: 20 },
  });
  gateway.cancelResponses.push({ status: 200, body: cancelInfo });
  await taskDetails(page).getByRole('button', { name: '取消任务' }).click();
  await expect(taskDetails(page).getByText('CANCELING')).toBeVisible();
  await expect(taskDetails(page).getByRole('button', { name: '取消任务' })).toHaveCount(0);
  await expect(taskDetails(page).getByRole('button', { name: '重新获取结果' })).toBeEnabled();
  expect(gateway.cancelledTaskIds).toEqual([taskId]);

  const terminalInfo = taskInfo(gateway.finishedTask, taskId, {
    status: 'SUCCEEDED',
    revision: '5',
  });
  gateway.taskDetails.set(taskId, terminalInfo);
  gateway.emitTaskState(terminalInfo.summary);
  await expect(taskDetails(page).getByText('SUCCEEDED')).toBeVisible();
  await expect(taskDetails(page).getByText('当前状态仅可查看，不提供写操作')).toBeVisible();

  await deviceList(page)
    .getByRole('button', { name: /模拟机器狗/ })
    .click();
  await selectFrame(page, 'map3');
  await expect(
    deviceDetails(page).getByText('任务入口不可用：设备不支持 navigation/navigate'),
  ).toBeVisible();
  await expect(deviceDetails(page).getByRole('button', { name: '开始导航' })).toHaveCount(0);
});

test('W07 keeps an unknown receipt and reuses the exact request only after manual verification', async ({
  page,
}) => {
  const gateway = new MockGateway();
  await gateway.install(page);
  const taskId = '44444444-4444-4444-8444-444444444444';
  const recoveredInfo = taskInfo(gateway.pendingTask, taskId, {
    status: 'PENDING',
    revision: '1',
  });
  gateway.submitResponses.push(
    {
      status: 504,
      body: { code: 'GATEWAY_TIMEOUT', message: 'submission timed out' },
    },
    { status: 202, body: recoveredInfo },
  );
  gateway.taskDetails.set(taskId, recoveredInfo);

  await page.goto('/');
  await expect(page.getByTestId('connection-status')).toHaveText('已同步');
  await deviceList(page)
    .getByRole('button', { name: /模拟无人机/ })
    .click();
  await page.getByRole('button', { name: '开始导航' }).click();
  await expect(page.getByTestId('current-frame')).toHaveText('map2');
  await pickMap2Target(page);

  await page.getByRole('button', { name: '确认发送' }).click();
  await expect(page.getByText('任务提交结果未知，请人工核实')).toBeVisible();
  await expect(page.getByText('submission timed out')).toBeVisible();
  await expect(page.getByRole('button', { name: '确认发送' })).toBeDisabled();
  expect(gateway.submittedRequests).toHaveLength(1);
  const original = gateway.submittedRequests[0];
  if (original === undefined) {
    throw new Error('original request missing');
  }
  await expect(page.getByText(`request_id：${original.request_id}`)).toBeVisible();

  await page.getByRole('button', { name: '确认同次运行并按原请求核实' }).click();
  await expect(taskDetails(page)).toBeVisible();
  expect(gateway.submittedRequests).toHaveLength(2);
  expect(gateway.submittedRequests[1]).toEqual(original);
});
