import { randomUUID } from 'node:crypto';

import { expect, test } from '@playwright/test';

import type { SubmitTaskRequest, TaskInfo } from '../src/api/types';
import {
  readMarker,
  sendCommand,
  waitForMarker,
  writeE2eReport,
  writeSignal,
} from './support/control';
import {
  arrowDirection,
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
  listTasks,
  pickMap2Target,
  readScale,
  submitMoveToFromForm,
  switchFrame,
  taskDetails,
  waitForResource,
  waitForTaskStatus,
  waitSynced,
} from './support/workbench';

test('W01/W02/W03/W04/G02/G07 real three-device flow', async ({ page }, testInfo) => {
  let taskPostCount = 0;
  page.on('request', (request) => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/v1/tasks') {
      taskPostCount += 1;
    }
  });

  await page.goto('/');
  await waitSynced(page);

  const frames = await fetchFrames(page);
  expect(frames.default_frame).toBe('map1');
  expect(frames.transforms).toHaveLength(1);
  expect(frames.transforms[0]).toMatchObject({
    parent: 'map1',
    child: 'map2',
    translation: { x: 100, y: 20, z: 5 },
  });

  const devices = await fetchDevices(page);
  expect(devices.devices.map((device) => device.device_id)).toEqual([
    'ROBOT-001',
    'UAV-001',
    'DOG-001',
  ]);
  expect(
    devices.devices.find((device) => device.device_id === 'UAV-001')?.supported_actions,
  ).toEqual(['navigation/navigate']);
  expect(
    devices.devices.find((device) => device.device_id === 'DOG-001')?.supported_actions,
  ).toEqual([]);
  for (const device of devices.devices) {
    expect(device.resource).toEqual({ status: 'FREE' });
  }

  const taskTypes = await fetchTaskTypes(page);
  expect(taskTypes.types.map((entry) => entry.task_type)).toContain('move_to');

  await expect(deviceList(page).getByRole('button')).toHaveCount(3);
  const frameOptions = await page.getByLabel('切换视图').locator('option').allTextContents();
  expect(new Set(frameOptions)).toEqual(new Set(['map1', 'map2', 'map3']));

  await expect(currentFrame(page)).toHaveText('map1');
  await expectVisibleInFrame(page, 2, 1);
  const uavCard = deviceList(page).getByRole('button', { name: /UAV-001/ });
  await expect(uavCard).toContainText('map1 (95.00, 30.00, 5.00) m · 90.0°');

  await page.getByRole('button', { name: '显示全部' }).click();
  const map1Stage = await getCanvasBox(page);
  const map1Scale = Math.min(
    (map1Stage.width - 96) / (95 - 10),
    (map1Stage.height - 96) / (30 - 10),
    200,
  );
  const uavMap1Screen = {
    u: map1Stage.width / 2 + map1Scale * (95 - 52.5),
    v: map1Stage.height / 2 - map1Scale * (30 - 20),
  };
  await expect.poll(() => arrowDirection(page, uavMap1Screen)).toBe('up');
  await testInfo.attach('p608-w01-map1-uav-arrow-up.png', {
    body: await page.screenshot(),
    contentType: 'image/png',
  });
  const map1StoredScale = await readScale(page);

  await switchFrame(page, 'map2');
  await expectVisibleInFrame(page, 2, 1);
  await deviceList(page)
    .getByRole('button', { name: /ROBOT-001/ })
    .click();
  await expect(detailsPanel(page).getByText('map2 (-10.00, 90.00, -5.00) m')).toBeVisible();
  await expect(detailsPanel(page).getByText('-90.0°')).toBeVisible();

  const map2Stage = await getCanvasBox(page);
  const map2ScaleBeforeZoom = await readScale(page);
  await page.mouse.move(map2Stage.x + map2Stage.width / 2, map2Stage.y + map2Stage.height / 2);
  await page.mouse.wheel(0, -180);
  await expect.poll(() => readScale(page)).toBeGreaterThan(map2ScaleBeforeZoom);
  const map2StoredScale = await readScale(page);

  await switchFrame(page, 'map1');
  expect(await readScale(page)).toBeCloseTo(map1StoredScale, 2);
  await switchFrame(page, 'map2');
  expect(await readScale(page)).toBeCloseTo(map2StoredScale, 2);

  await switchFrame(page, 'map3');
  await expectVisibleInFrame(page, 1, 2);
  await deviceList(page)
    .getByRole('button', { name: /DOG-001/ })
    .click();
  await expect(detailsPanel(page).getByText('map3 (20.00, 30.00, 0.00) m')).toBeVisible();
  await expect(detailsPanel(page).getByText('45.0°')).toBeVisible();
  await expect(
    detailsPanel(page).getByText('任务入口不可用：设备不支持 navigation/navigate'),
  ).toBeVisible();
  await expect(detailsPanel(page).getByRole('button', { name: '开始导航' })).toHaveCount(0);

  await switchFrame(page, 'map1');
  await deviceList(page)
    .getByRole('button', { name: /UAV-001/ })
    .click();
  await expect(detailsPanel(page).getByText('map1 (95.00, 30.00, 5.00) m')).toBeVisible();
  const initialUav = await getDevice(page, 'UAV-001');
  const initialObservedAt = Date.parse(initialUav.state?.observed_at ?? '');
  expect(Number.isFinite(initialObservedAt)).toBe(true);

  await beginUavNavigation(page);
  const pick = await pickMap2Target(page, 20, 35);
  expect(pick.world.frame).toBe('map2');
  expect(pick.pixelErrorX, JSON.stringify(pick)).toBeLessThanOrEqual(0.51);
  expect(pick.pixelErrorY, JSON.stringify(pick)).toBeLessThanOrEqual(0.51);
  await expect(draftChip(page)).toContainText('预览 map2 (20.00, 35.00, 0.00) m');
  await page.getByLabel('速度 (m/s)').fill('1');
  const submitted = await submitMoveToFromForm(page);
  expect(submitted.status).toBe(202);
  const taskId = submitted.taskInfo.summary.task_id;
  expect(submitted.requestBody.request_id).toMatch(
    /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
  );
  expect(submitted.requestBody).toMatchObject({
    task_type: 'move_to',
    params: {
      device_id: 'UAV-001',
      target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
      speed_mps: 1,
    },
  });
  await expect(taskDetails(page)).toBeVisible();
  await expect(
    taskDetails(page).getByText('PENDING').or(taskDetails(page).getByText('RUNNING')),
  ).toBeVisible();

  await waitForMarker(`enqueued-${taskId}.json`);
  const enqueued = readMarker<{
    sequence: number;
    task_id: string;
    device_id: string;
    frame_id: string;
    x: number;
    y: number;
    z: number;
    speed_mps: number;
  }>(`enqueued-${taskId}.json`);
  expect(enqueued).toMatchObject({
    sequence: 1,
    task_id: taskId,
    device_id: 'UAV-001',
    frame_id: 'map2',
    x: 20,
    y: 35,
    z: 0,
    speed_mps: 1,
  });
  expect((await getTask(page, taskId)).params).toMatchObject(submitted.requestBody.params);
  await waitForResource(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: taskId,
    ref_count: 1,
  });

  const wrongRequest: SubmitTaskRequest = {
    request_id: randomUUID(),
    task_type: 'move_to',
    params: {
      device_id: 'UAV-001',
      target: { local: { frame_id: 'map1', x: 20, y: 35, z: 0 } },
      speed_mps: 1,
    },
  };
  const wrongResponse = await fetchJson<TaskInfo>(page, '/api/v1/tasks', {
    method: 'POST',
    body: wrongRequest,
  });
  expect(wrongResponse.status).toBe(202);
  const wrongTaskId = wrongResponse.body.summary.task_id;
  await waitForTaskStatus(page, wrongTaskId, 'FAILED', 'UNSUPPORTED_FRAME');
  expect(readMarker<{ count: number }>('enqueue-count.json').count).toBe(1);
  await waitForResource(page, 'UAV-001', {
    status: 'OCCUPIED',
    owner_task_id: taskId,
    ref_count: 1,
  });

  writeSignal(`start-${taskId}.json`, { task_id: taskId });
  await waitForMarker(`started-${taskId}.json`);
  await expect(taskDetails(page).getByText('RUNNING', { exact: true })).toBeVisible();
  await sendCommand({ op: 'advance', seconds: 10 });
  await expect(taskDetails(page).getByText('剩余距离：21.62 m')).toBeVisible();

  await expect
    .poll(async () => {
      const local = (await getDevice(page, 'UAV-001')).state?.pose?.position.local;
      return local?.x;
    })
    .toBeCloseTo(13.16227766, 5);
  await expect
    .poll(async () => {
      const local = (await getDevice(page, 'UAV-001')).state?.pose?.position.local;
      return local?.y;
    })
    .toBeCloseTo(14.48683298, 5);
  const movingDevice = await getDevice(page, 'UAV-001');
  expect(Date.parse(movingDevice.state?.observed_at ?? '')).toBeGreaterThan(initialObservedAt);

  await switchFrame(page, 'map1');
  await expect(taskDetails(page).getByText('map1 (65.00, 40.00, 5.00) m')).toBeVisible();
  await expect(taskDetails(page).getByText('RUNNING', { exact: true })).toBeVisible();

  await sendCommand({ op: 'advance', seconds: 22 });
  await expect(taskDetails(page).getByText('SUCCEEDED', { exact: true })).toBeVisible();
  await expect(taskDetails(page).getByText('最终位置：map2 (20.00, 35.00, 0.00) m')).toBeVisible();
  const finalDevice = await waitForResource(page, 'UAV-001', { status: 'FREE' });
  const finalTask = await getTask(page, taskId);
  const listedTask = (await listTasks(page)).tasks.find((summary) => summary.task_id === taskId);
  expect(finalTask.summary).toMatchObject({
    status: 'SUCCEEDED',
    task_type: 'move_to',
  });
  expect(listedTask).toEqual(finalTask.summary);
  expect(finalTask.result).toMatchObject({
    final_position: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
    remaining_distance_m: 0,
  });

  const postsBeforeDraft = taskPostCount;
  await deviceList(page)
    .getByRole('button', { name: /UAV-001/ })
    .click();
  await detailsPanel(page).getByRole('button', { name: '开始导航' }).click();
  await expect(currentFrame(page)).toHaveText('map2');
  const draftStage = await getCanvasBox(page);
  await page.mouse.click(
    draftStage.x + draftStage.width * 0.55,
    draftStage.y + draftStage.height * 0.45,
  );
  await expect(draftChip(page)).toBeVisible();
  await switchFrame(page, 'map1');
  await expect(page.getByText('视图已切换，选点草稿已失效')).toBeVisible();
  await expect(draftChip(page)).toHaveCount(0);
  expect(taskPostCount).toBe(postsBeforeDraft);

  writeE2eReport({
    scenario: 'full_flow',
    task_id: taskId,
    request_id: submitted.requestBody.request_id,
    submitted_payload: submitted.requestBody,
    enqueued,
    wrong_frame_task_id: wrongTaskId,
    visible_counts: {
      map1: [2, 1],
      map2: [2, 1],
      map3: [1, 2],
    },
    scales: {
      map1: map1StoredScale,
      map2: map2StoredScale,
    },
    pointer: {
      world: pick.world,
      pixel_error_x: pick.pixelErrorX,
      pixel_error_y: pick.pixelErrorY,
    },
    target_map1: 'map1 (65.00, 40.00, 5.00) m',
    final_status: finalTask.summary.status,
    final_result: finalTask.result,
    resource_status: finalDevice.resource.status,
    draft_invalidated: true,
    task_post_count_after_invalidation: taskPostCount,
  });
});
