import { randomUUID } from 'node:crypto';
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { performance } from 'node:perf_hooks';

import {
  expect,
  test,
  type BrowserContext,
  type Page,
  type WebSocketRoute,
} from '@playwright/test';

import type {
  Device,
  Resource,
  ResourceStatus,
  SubmitTaskRequest,
  TaskInfo,
  TaskSummary,
} from '../src/api/types';
import {
  beginUavNavigation,
  deviceList,
  detailsPanel,
  draftChip,
  fetchDevices,
  fetchJson,
  getCanvasBox,
  getDevice,
  getTask,
  listTasks,
  submitMoveToFromForm,
  switchFrame,
  taskDetails,
  waitSynced,
} from './support/workbench';

interface Target {
  readonly x: number;
  readonly y: number;
}

interface Submission {
  readonly taskId: string;
  readonly requestId: string;
  readonly submittedAt: number;
}

interface ExpectedResource {
  readonly status: ResourceStatus;
  readonly owner_task_id?: string;
  readonly ref_count?: number;
}

type TaskCategory = 'warmup' | 'normal' | 'cancel' | 'conflict_holder' | 'conflict' | 'reacquire';

type SecondPageMode = 'normal' | 'delayed' | 'reconnect';

interface TaskCategoryBuckets {
  warmup: string[];
  normal: string[];
  cancel: string[];
  conflict_holder: string[];
  conflict: string[];
  reacquire: string[];
}

interface BrowserResult {
  schema_version: 1;
  run_id: string;
  case_id: 'A7-10';
  status: 'PASSED' | 'FAILED';
  requested_duration_ms: number;
  observation_elapsed_ms: number;
  cycles_started: number;
  cycles_completed: number;
  browser_version: string;
  second_page_task_posts: number;
  blocked_second_page_reconnects: number;
  page_errors: string[];
  task_categories: TaskCategoryBuckets;
  error: string | null;
  finished_at_utc: string;
}

interface EmitFields {
  readonly component?: string;
  readonly operation?: string | null;
  readonly result?: string | null;
  readonly task_id?: string | null;
  readonly request_id?: string | null;
  readonly status?: string | null;
  readonly reason?: string | null;
  readonly duration_ms?: number | null;
  readonly detail?: Record<string, unknown> | null;
}

const TARGETS: readonly Target[] = [
  { x: 20, y: 35 },
  { x: 20, y: 60 },
  { x: 10, y: 50 },
  { x: 30, y: 45 },
];
const SOAK_DURATION_MS = 3_600_000;
const SEGMENT_DURATION_MS = 300_000;
const CANCEL_OFFSET_MS = 60_000;
const HOLDER_OFFSET_MS = 120_000;
const CONFLICT_OFFSET_MS = 180_000;
const REACQUIRE_OFFSET_MS = 240_000;
const HOLDER_DISTANCE_M = 42.0;
const HOLDER_SPEED_MPS = 0.5;
const FIRST_FAULT_TAG = 1;
const LAST_FAULT_TAG = 19;
const SECOND_PAGE_MODES: readonly SecondPageMode[] = ['normal', 'delayed', 'reconnect'];
const ACTIVE_TASK_STATUSES = new Set<TaskSummary['status']>(['PENDING', 'RUNNING', 'CANCELING']);
const TERMINAL_TASK_STATUSES = new Set<TaskSummary['status']>([
  'SUCCEEDED',
  'FAILED',
  'CANCELED',
  'UNKNOWN',
]);

function requiredEnv(name: string): string {
  const value = process.env[name];
  if (value === undefined || value.length === 0) {
    throw new Error(`${name} is required for the Phase 7 soak run`);
  }
  return value;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? `${error.name}: ${error.message}` : String(error);
}

function createBuckets(): TaskCategoryBuckets {
  return {
    warmup: [],
    normal: [],
    cancel: [],
    conflict_holder: [],
    conflict: [],
    reacquire: [],
  };
}

function distance(left: Target, right: Target): number {
  return Math.hypot(left.x - right.x, left.y - right.y);
}

function requireNormalSoakSpeed(speedMps: number): number {
  const tag = Math.round((speedMps - 0.1) * 100);
  if (tag >= FIRST_FAULT_TAG && tag <= LAST_FAULT_TAG) {
    throw new Error(`speed ${speedMps} m/s collides with Phase 7 test-worker fault tag ${tag}`);
  }
  return speedMps;
}

function revisionValue(revision: string): bigint {
  if (!/^\d+$/.test(revision)) {
    throw new Error(`task revision is not a non-negative integer: ${revision}`);
  }
  return BigInt(revision);
}

function resourceMatches(actual: Resource, expected: ExpectedResource): boolean {
  return (
    actual.status === expected.status &&
    (expected.owner_task_id === undefined || actual.owner_task_id === expected.owner_task_id) &&
    (expected.ref_count === undefined || actual.ref_count === expected.ref_count)
  );
}

function taskCard(page: Page, taskId: string) {
  return page
    .locator('section[aria-label="最近任务"]')
    .getByRole('button', { name: new RegExp(taskId) });
}

async function waitTaskState(
  page: Page,
  taskId: string,
  expectedStatus: TaskSummary['status'],
  expectedReason?: string,
  timeout = 120_000,
): Promise<TaskInfo> {
  const expected =
    expectedReason === undefined ? expectedStatus : `${expectedStatus}:${expectedReason}`;
  await expect
    .poll(
      async () => {
        const response = await fetchJson<TaskInfo>(
          page,
          `/api/v1/tasks/${encodeURIComponent(taskId)}`,
        );
        if (response.status !== 200) {
          return `HTTP_${response.status}`;
        }
        const summary = response.body.summary;
        const actual =
          expectedReason === undefined
            ? summary.status
            : `${summary.status}:${summary.reason ?? ''}`;
        if (
          TERMINAL_TASK_STATUSES.has(expectedStatus) &&
          TERMINAL_TASK_STATUSES.has(summary.status) &&
          actual !== expected
        ) {
          throw new Error(`task ${taskId} reached ${actual}, expected ${expected}`);
        }
        return actual;
      },
      { timeout, message: `waiting for task ${taskId} to reach ${expected}` },
    )
    .toBe(expected);
  return getTask(page, taskId);
}

async function waitResourceState(
  page: Page,
  deviceId: string,
  expected: ExpectedResource,
  timeout = 60_000,
): Promise<Device> {
  await expect
    .poll(async () => resourceMatches((await getDevice(page, deviceId)).resource, expected), {
      timeout,
      message: `waiting for ${deviceId} resource ${JSON.stringify(expected)}`,
    })
    .toBe(true);
  return getDevice(page, deviceId);
}

async function readUavPose(page: Page): Promise<{ frame: string; x: number; y: number }> {
  const uav = await getDevice(page, 'UAV-001');
  const local = uav.state?.pose?.position.local;
  if (local === undefined) {
    throw new Error('UAV-001 local pose is unavailable');
  }
  return { frame: local.frame_id, x: local.x, y: local.y };
}

async function chooseTarget(page: Page, avoid?: Target): Promise<Target> {
  const current = await readUavPose(page);
  const candidates = TARGETS.filter(
    (candidate) => avoid === undefined || candidate.x !== avoid.x || candidate.y !== avoid.y,
  );
  const first = candidates[0];
  if (first === undefined) {
    throw new Error('no navigation targets remain after exclusion');
  }
  let selected = first;
  let selectedDistance = distance(current, first);
  for (const candidate of candidates.slice(1)) {
    const candidateDistance = distance(current, candidate);
    if (candidateDistance > selectedDistance) {
      selected = candidate;
      selectedDistance = candidateDistance;
    }
  }
  if (selectedDistance < 5) {
    throw new Error(
      `all candidate targets are too close to current UAV pose ` +
        `(${current.frame}: ${current.x.toFixed(2)}, ${current.y.toFixed(2)})`,
    );
  }
  return selected;
}

async function paceUntil(page: Page, targetMonotonicMs: number): Promise<void> {
  const remainingMs = targetMonotonicMs - performance.now();
  if (remainingMs > 0) {
    await page.waitForTimeout(Math.ceil(remainingMs));
  }
}

test('A7-10 real-time 3600-second three-Mock two-page mixed run', async ({
  browser,
  page,
  context,
}, testInfo) => {
  const durationMs = SOAK_DURATION_MS;
  const outputDirectory = requiredEnv('PHASE7_SOAK_OUTPUT_DIR');
  const runId = requiredEnv('PHASE7_RUN_ID');
  mkdirSync(outputDirectory, { recursive: true });
  const eventsPath = join(outputDirectory, 'events.jsonl');
  const resultPath = join(outputDirectory, 'browser-result.json');
  const browserVersion = browser.version();
  test.setTimeout(durationMs + 300_000);

  const buckets = createBuckets();
  const pageErrors: string[] = [];
  let sequence = 0;
  let observationStartedAt: number | null = null;
  let secondTaskPostCount = 0;
  let blockedSecondPageReconnects = 0;
  let cyclesStarted = 0;
  let cyclesCompleted = 0;
  let secondPageOperationIndex = 0;
  let observationElapsedMs = 0;
  let failure: unknown = null;
  let secondContext: BrowserContext | null = null;
  let secondPage: Page | null = null;

  function emit(event: string, fields: EmitFields = {}): void {
    sequence += 1;
    const relativeSeconds =
      observationStartedAt === null ? null : (performance.now() - observationStartedAt) / 1000;
    appendFileSync(
      eventsPath,
      `${JSON.stringify({
        schema_version: 1,
        seq: sequence,
        run_id: runId,
        case_id: 'A7-10',
        variant: 'normal_three_mock_two_page',
        component: fields.component ?? 'browser',
        event,
        relative_s: relativeSeconds,
        wall_time: new Date().toISOString(),
        operation: fields.operation ?? null,
        result: fields.result ?? null,
        task_id: fields.task_id ?? null,
        request_id: fields.request_id ?? null,
        status: fields.status ?? null,
        reason: fields.reason ?? null,
        duration_ms: fields.duration_ms ?? null,
        detail: fields.detail ?? null,
      })}\n`,
      'utf8',
    );
  }

  function recordCategory(category: TaskCategory, taskId: string): void {
    buckets[category].push(taskId);
  }

  function recordPageError(origin: string, error: Error): void {
    pageErrors.push(`${origin}: ${error.message}`);
  }

  async function submitUiMove(
    targetPage: Page,
    category: TaskCategory,
    target: Target,
    speedMps: number,
  ): Promise<Submission> {
    requireNormalSoakSpeed(speedMps);
    const prepareStartedAt = performance.now();
    await beginUavNavigation(targetPage);
    await targetPage.getByRole('button', { name: '显示全部' }).click();
    const canvas = await getCanvasBox(targetPage);
    await targetPage.mouse.click(canvas.x + canvas.width * 0.25, canvas.y + canvas.height * 0.75);
    await expect(draftChip(targetPage)).toBeVisible();
    await targetPage.getByLabel('目标 X (m)').fill(String(target.x));
    await targetPage.getByLabel('目标 X (m)').blur();
    await targetPage.getByLabel('目标 Y (m)').fill(String(target.y));
    await targetPage.getByLabel('目标 Y (m)').blur();
    await targetPage.getByLabel('速度 (m/s)').fill(String(speedMps));
    const requestStartedAt = performance.now();
    const submitted = await submitMoveToFromForm(targetPage);
    const responseDurationMs = performance.now() - requestStartedAt;
    expect(submitted.status).toBe(202);
    expect(submitted.requestBody).toMatchObject({
      task_type: 'move_to',
      params: {
        device_id: 'UAV-001',
        target: {
          local: {
            frame_id: 'map2',
            x: target.x,
            y: target.y,
            z: 0,
          },
        },
        speed_mps: speedMps,
      },
    });
    const taskId = submitted.taskInfo.summary.task_id;
    const requestId = submitted.requestBody.request_id;
    recordCategory(category, taskId);
    emit('task_submitted', {
      operation: category,
      result: 'accepted',
      task_id: taskId,
      request_id: requestId,
      duration_ms: responseDurationMs,
      detail: {
        ui_prepare_ms: requestStartedAt - prepareStartedAt,
        speed_mps: speedMps,
        target,
      },
    });
    return { taskId, requestId, submittedAt: requestStartedAt };
  }

  async function submitConflict(
    targetPage: Page,
    target: Target,
    holderTaskId: string,
  ): Promise<Submission> {
    const requestId = randomUUID();
    const request: SubmitTaskRequest = {
      request_id: requestId,
      task_type: 'move_to',
      params: {
        device_id: 'UAV-001',
        target: {
          local: {
            frame_id: 'map2',
            x: target.x,
            y: target.y,
            z: 0,
          },
        },
        speed_mps: requireNormalSoakSpeed(1),
      },
    };
    const startedAt = performance.now();
    const response = await fetchJson<TaskInfo>(targetPage, '/api/v1/tasks', {
      method: 'POST',
      body: request,
    });
    expect(response.status).toBe(202);
    const taskId = response.body.summary.task_id;
    recordCategory('conflict', taskId);
    emit('task_submitted', {
      operation: 'conflict',
      result: 'accepted',
      task_id: taskId,
      request_id: requestId,
      duration_ms: performance.now() - startedAt,
      detail: { holder_task_id: holderTaskId, target },
    });
    return { taskId, requestId, submittedAt: startedAt };
  }

  function emitTaskCompleted(category: TaskCategory, submission: Submission, info: TaskInfo): void {
    emit('task_completed', {
      operation: category,
      result: 'ok',
      task_id: submission.taskId,
      request_id: submission.requestId,
      status: info.summary.status,
      reason: info.summary.reason ?? null,
      duration_ms: performance.now() - submission.submittedAt,
    });
  }

  async function installSecondPage(targetPage: Page): Promise<{
    runOperation: (mode: SecondPageMode, taskId: string) => Promise<void>;
    pageErrorCount: number;
  }> {
    let activeRoute: WebSocketRoute | null = null;
    let blockReconnect = false;
    let pauseIncoming = false;
    let bufferedIncoming: Array<string | Buffer> = [];
    let flushIncoming = (): void => undefined;
    let pageErrorCount = 0;

    targetPage.on('request', (request) => {
      if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/v1/tasks') {
        secondTaskPostCount += 1;
      }
    });
    targetPage.on('pageerror', (error) => {
      pageErrorCount += 1;
      recordPageError('second-page', error);
    });
    await targetPage.routeWebSocket(
      (url) => url.pathname === '/api/v1/events',
      async (pageSocket) => {
        if (blockReconnect) {
          blockedSecondPageReconnects += 1;
          await pageSocket.close({ code: 1011, reason: 'phase7-soak-blocked-reconnect' });
          return;
        }
        const serverSocket = pageSocket.connectToServer();
        activeRoute = pageSocket;
        bufferedIncoming = [];
        serverSocket.onMessage((message) => {
          if (pauseIncoming) {
            bufferedIncoming.push(message);
            return;
          }
          pageSocket.send(message);
        });
        flushIncoming = () => {
          const pending = bufferedIncoming.splice(0);
          for (const message of pending) {
            pageSocket.send(message);
          }
        };
      },
    );

    async function runOperation(mode: SecondPageMode, taskId: string): Promise<void> {
      const startedAt = performance.now();
      const before = await getTask(targetPage, taskId);
      let bufferedFrames = 0;
      if (mode === 'normal') {
        await expect(taskCard(targetPage, taskId)).toBeVisible({ timeout: 20_000 });
      } else if (mode === 'delayed') {
        pauseIncoming = true;
        await targetPage.waitForTimeout(1500);
        pauseIncoming = false;
        bufferedFrames = bufferedIncoming.length;
        if (bufferedFrames === 0) {
          throw new Error(`second page buffered no frames for active task ${taskId}`);
        }
        flushIncoming();
        await expect(taskCard(targetPage, taskId)).toBeVisible({ timeout: 20_000 });
      } else {
        const route = activeRoute;
        if (route === null) {
          throw new Error('second page WebSocket route is missing before reconnect');
        }
        blockReconnect = true;
        await route.close({ code: 1011, reason: 'phase7-soak-page-disconnect' });
        await expect(targetPage.getByTestId('connection-status')).toHaveText('未同步（只读）', {
          timeout: 15_000,
        });
        blockReconnect = false;
        await waitSynced(targetPage);
        await expect(taskCard(targetPage, taskId)).toBeVisible({ timeout: 20_000 });
      }
      const after = await getTask(targetPage, taskId);
      if (revisionValue(after.summary.revision) < revisionValue(before.summary.revision)) {
        throw new Error(
          `second page revision regressed for ${taskId}: ` +
            `${before.summary.revision} -> ${after.summary.revision}`,
        );
      }
      if (secondTaskPostCount !== 0) {
        throw new Error(
          `second page sent ${String(secondTaskPostCount)} task POST requests; expected 0`,
        );
      }
      emit('second_page_operation', {
        operation: mode,
        result: 'ok',
        task_id: taskId,
        status: after.summary.status,
        duration_ms: performance.now() - startedAt,
        detail: {
          buffered_frames: bufferedFrames,
          blocked_reconnect_attempts: blockedSecondPageReconnects,
          revision_before: before.summary.revision,
          revision_after: after.summary.revision,
        },
      });
    }

    return {
      runOperation,
      get pageErrorCount(): number {
        return pageErrorCount;
      },
    };
  }

  try {
    page.on('pageerror', (error) => recordPageError('main-page', error));
    if (context.pages().length !== 1) {
      throw new Error(`expected one main page, found ${String(context.pages().length)}`);
    }
    const baseURL = testInfo.project.use.baseURL;
    if (typeof baseURL !== 'string' || baseURL.length === 0) {
      throw new Error('main Playwright project baseURL is unavailable');
    }
    const viewport = page.viewportSize();
    secondContext = await browser.newContext({
      baseURL,
      ...(viewport === null ? {} : { viewport }),
    });
    secondPage = await secondContext.newPage();
    const secondPageController = await installSecondPage(secondPage);

    await Promise.all([page.goto('/'), secondPage.goto('/')]);
    await Promise.all([waitSynced(page), waitSynced(secondPage)]);
    const [mainDevices, secondDevices] = await Promise.all([
      fetchDevices(page),
      fetchDevices(secondPage),
    ]);
    const expectedDeviceIds = ['ROBOT-001', 'UAV-001', 'DOG-001'];
    expect(mainDevices.devices.map((device) => device.device_id)).toEqual(expectedDeviceIds);
    expect(secondDevices.devices.map((device) => device.device_id)).toEqual(expectedDeviceIds);
    for (const device of mainDevices.devices) {
      expect(device.resource.status).toBe('FREE');
    }
    expect(secondTaskPostCount).toBe(0);
    emit('pages_ready', {
      result: 'ok',
      detail: {
        browser_version: browserVersion,
        device_ids: expectedDeviceIds,
        main_page_synced: true,
        second_page_synced: true,
      },
    });

    await switchFrame(page, 'map1');
    await expect(deviceList(page)).toBeVisible();
    emit('warmup_started', { operation: 'warmup_navigation' });
    const warmup = await submitUiMove(page, 'warmup', TARGETS[0] ?? { x: 20, y: 35 }, 1.5);
    await waitTaskState(page, warmup.taskId, 'RUNNING', undefined, 30_000);
    await waitResourceState(page, 'UAV-001', {
      status: 'OCCUPIED',
      owner_task_id: warmup.taskId,
      ref_count: 1,
    });
    const warmupInfo = await waitTaskState(page, warmup.taskId, 'SUCCEEDED', undefined, 120_000);
    await waitResourceState(page, 'UAV-001', { status: 'FREE' }, 60_000);
    await expect(taskCard(secondPage, warmup.taskId)).toBeVisible({ timeout: 20_000 });
    emitTaskCompleted('warmup', warmup, warmupInfo);
    const warmupTasks = await listTasks(page);
    if (warmupTasks.tasks.some((task) => ACTIVE_TASK_STATUSES.has(task.status))) {
      throw new Error('active tasks remain after warmup');
    }
    const warmupDevices = await fetchDevices(page);
    if (warmupDevices.devices.some((device) => device.resource.status !== 'FREE')) {
      throw new Error('resources remain occupied after warmup');
    }
    emit('warmup_completed', {
      operation: 'warmup_navigation',
      result: 'ok',
      task_id: warmup.taskId,
      status: warmupInfo.summary.status,
      detail: { resource_status: 'FREE', active_tasks: 0 },
    });

    observationStartedAt = performance.now();
    const deadline = observationStartedAt + durationMs;
    emit('observation_started', {
      operation: 'continuous_observation',
      result: 'ok',
      detail: { requested_duration_ms: durationMs },
    });

    while (performance.now() < deadline) {
      const cycleStart = observationStartedAt + cyclesStarted * SEGMENT_DURATION_MS;
      if (cycleStart >= deadline) {
        await paceUntil(page, deadline);
        break;
      }
      const cycleIndex = cyclesStarted;
      cyclesStarted += 1;
      await paceUntil(page, cycleStart);
      emit('cycle_started', {
        operation: 'mixed_cycle',
        detail: {
          cycle: cycleIndex,
          scheduled_start_s: (cycleIndex * SEGMENT_DURATION_MS) / 1000,
        },
      });

      await switchFrame(page, 'map1');
      const robot = await getDevice(page, 'ROBOT-001');
      expect(robot.state?.connected).toBe(true);
      await deviceList(page)
        .getByRole('button', { name: /DOG-001/ })
        .click();
      await expect(detailsPanel(page).getByRole('button', { name: '开始导航' })).toHaveCount(0);

      if (performance.now() >= deadline) {
        break;
      }
      const normalTarget = await chooseTarget(page);
      const normal = await submitUiMove(page, 'normal', normalTarget, 1.5);
      await waitTaskState(page, normal.taskId, 'RUNNING', undefined, 30_000);
      await waitResourceState(page, 'UAV-001', {
        status: 'OCCUPIED',
        owner_task_id: normal.taskId,
        ref_count: 1,
      });
      const mode = SECOND_PAGE_MODES[secondPageOperationIndex % SECOND_PAGE_MODES.length];
      if (mode === undefined) {
        throw new Error('second page mode rotation is empty');
      }
      secondPageOperationIndex += 1;
      await secondPageController.runOperation(mode, normal.taskId);
      const normalInfo = await waitTaskState(page, normal.taskId, 'SUCCEEDED', undefined, 120_000);
      await waitResourceState(page, 'UAV-001', { status: 'FREE' }, 60_000);
      const normalPose = await readUavPose(page);
      expect(normalPose.frame).toBe('map2');
      expect(normalPose.x).toBeCloseTo(normalTarget.x, 5);
      expect(normalPose.y).toBeCloseTo(normalTarget.y, 5);
      emitTaskCompleted('normal', normal, normalInfo);

      await paceUntil(page, cycleStart + CANCEL_OFFSET_MS);
      if (performance.now() >= deadline) {
        break;
      }
      const cancelTarget = await chooseTarget(page, normalTarget);
      const cancel = await submitUiMove(page, 'cancel', cancelTarget, 1);
      await waitTaskState(page, cancel.taskId, 'RUNNING', undefined, 30_000);
      await waitResourceState(page, 'UAV-001', {
        status: 'OCCUPIED',
        owner_task_id: cancel.taskId,
        ref_count: 1,
      });
      const cancelStartedAt = performance.now();
      const cancelResponsePromise = page.waitForResponse(
        (response) =>
          response.request().method() === 'POST' &&
          new URL(response.url()).pathname ===
            `/api/v1/tasks/${encodeURIComponent(cancel.taskId)}/cancel`,
      );
      await expect(taskDetails(page).getByRole('button', { name: '取消任务' })).toBeVisible({
        timeout: 10_000,
      });
      await taskDetails(page).getByRole('button', { name: '取消任务' }).click();
      const cancelResponse = await cancelResponsePromise;
      expect(cancelResponse.status()).toBe(200);
      emit('cancel_requested', {
        operation: 'cancel',
        result: 'accepted',
        task_id: cancel.taskId,
        duration_ms: performance.now() - cancelStartedAt,
      });
      const cancelledInfo = await waitTaskState(page, cancel.taskId, 'CANCELED', undefined, 60_000);
      await waitResourceState(page, 'UAV-001', { status: 'FREE' }, 60_000);
      const cancelCompletedAt = performance.now();
      emitTaskCompleted('cancel', cancel, cancelledInfo);
      emit('control_latency', {
        operation: 'cancel_stop',
        result: 'ok',
        task_id: cancel.taskId,
        duration_ms: cancelCompletedAt - cancelStartedAt,
      });

      await paceUntil(page, cycleStart + HOLDER_OFFSET_MS);
      if (performance.now() >= deadline) {
        break;
      }
      const holderPose = await readUavPose(page);
      const holderAngle = (cycleIndex * Math.PI) / 3;
      const holderTarget = {
        x: Number((holderPose.x + Math.cos(holderAngle) * HOLDER_DISTANCE_M).toFixed(2)),
        y: Number((holderPose.y + Math.sin(holderAngle) * HOLDER_DISTANCE_M).toFixed(2)),
      };
      if (distance(holderPose, holderTarget) < 40) {
        throw new Error('holder target is shorter than the required 40m path');
      }
      const holder = await submitUiMove(page, 'conflict_holder', holderTarget, HOLDER_SPEED_MPS);
      await waitTaskState(page, holder.taskId, 'RUNNING', undefined, 30_000);
      await waitResourceState(page, 'UAV-001', {
        status: 'OCCUPIED',
        owner_task_id: holder.taskId,
        ref_count: 1,
      });
      const holderMode = SECOND_PAGE_MODES[secondPageOperationIndex % SECOND_PAGE_MODES.length];
      if (holderMode === undefined) {
        throw new Error('second page mode rotation is empty');
      }
      secondPageOperationIndex += 1;
      await secondPageController.runOperation(holderMode, holder.taskId);
      await paceUntil(page, cycleStart + CONFLICT_OFFSET_MS);
      const holderBeforeConflict = await getTask(page, holder.taskId);
      expect(holderBeforeConflict.summary.status).toBe('RUNNING');
      const conflictTarget = await chooseTarget(page, holderTarget);
      const conflict = await submitConflict(page, conflictTarget, holder.taskId);
      const conflictInfo = await waitTaskState(
        page,
        conflict.taskId,
        'FAILED',
        'DEVICE_BUSY',
        30_000,
      );
      emitTaskCompleted('conflict', conflict, conflictInfo);
      await waitResourceState(page, 'UAV-001', {
        status: 'OCCUPIED',
        owner_task_id: holder.taskId,
        ref_count: 1,
      });
      const holderInfo = await waitTaskState(page, holder.taskId, 'SUCCEEDED', undefined, 120_000);
      await waitResourceState(page, 'UAV-001', { status: 'FREE' }, 60_000);
      emitTaskCompleted('conflict_holder', holder, holderInfo);

      await paceUntil(page, cycleStart + REACQUIRE_OFFSET_MS);
      if (performance.now() >= deadline) {
        break;
      }
      const reacquireTarget = await chooseTarget(page, holderTarget);
      const reacquire = await submitUiMove(page, 'reacquire', reacquireTarget, 1.5);
      await waitTaskState(page, reacquire.taskId, 'RUNNING', undefined, 30_000);
      await waitResourceState(page, 'UAV-001', {
        status: 'OCCUPIED',
        owner_task_id: reacquire.taskId,
        ref_count: 1,
      });
      const reacquireInfo = await waitTaskState(
        page,
        reacquire.taskId,
        'SUCCEEDED',
        undefined,
        120_000,
      );
      await waitResourceState(page, 'UAV-001', { status: 'FREE' }, 60_000);
      const reacquirePose = await readUavPose(page);
      expect(reacquirePose.frame).toBe('map2');
      expect(reacquirePose.x).toBeCloseTo(reacquireTarget.x, 5);
      expect(reacquirePose.y).toBeCloseTo(reacquireTarget.y, 5);
      emitTaskCompleted('reacquire', reacquire, reacquireInfo);
      cyclesCompleted += 1;
    }

    const remainingMs = deadline - performance.now();
    if (remainingMs > 0) {
      await page.waitForTimeout(Math.ceil(remainingMs));
    }
    observationElapsedMs = performance.now() - observationStartedAt;
    if (observationElapsedMs < durationMs) {
      throw new Error(
        `observation ended early: ${observationElapsedMs.toFixed(1)}ms < ${durationMs}ms`,
      );
    }
    emit('observation_stopping_new_work', {
      operation: 'continuous_observation',
      result: 'ok',
      duration_ms: observationElapsedMs,
      detail: { cycles_started: cyclesStarted, cycles_completed: cyclesCompleted },
    });
    emit('observation_completed', {
      operation: 'continuous_observation',
      result: 'ok',
      duration_ms: observationElapsedMs,
      detail: { requested_duration_ms: durationMs },
    });

    await waitSynced(secondPage);
    const [mainTasks, secondTasks, finalMainDevices, finalSecondDevices] = await Promise.all([
      listTasks(page),
      listTasks(secondPage),
      fetchDevices(page),
      fetchDevices(secondPage),
    ]);
    const activeTasks = mainTasks.tasks
      .filter((task) => ACTIVE_TASK_STATUSES.has(task.status))
      .map((task) => `${task.task_id}:${task.status}`);
    if (activeTasks.length !== 0) {
      throw new Error(`active tasks remain before page closure: ${activeTasks.join(', ')}`);
    }
    const occupiedResources = finalMainDevices.devices
      .filter((device) => device.resource.status !== 'FREE')
      .map((device) => `${device.device_id}:${device.resource.status}`);
    if (occupiedResources.length !== 0) {
      throw new Error(
        `occupied resources remain before page closure: ${occupiedResources.join(', ')}`,
      );
    }
    if (secondTaskPostCount !== 0) {
      throw new Error(
        `second page sent ${String(secondTaskPostCount)} task POST requests; expected 0`,
      );
    }
    expect(secondTasks).toEqual(mainTasks);
    expect(finalSecondDevices).toEqual(finalMainDevices);
    emit('final_snapshot_verified', {
      result: 'ok',
      detail: {
        retained_tasks: mainTasks.tasks.length,
        active_tasks: 0,
        occupied_resources: 0,
        second_page_posts: secondTaskPostCount,
        second_page_reconnects_blocked: blockedSecondPageReconnects,
      },
    });

    await secondPage.close();
    await secondContext.close();
    secondPage = null;
    secondContext = null;
    await page.close();
    emit('pages_closed', {
      result: 'ok',
      duration_ms: performance.now() - observationStartedAt,
      detail: { page_error_count: pageErrors.length },
    });
    if (pageErrors.length !== 0) {
      throw new Error(`browser page errors occurred: ${pageErrors.join('; ')}`);
    }
    if (secondPageController.pageErrorCount !== 0) {
      throw new Error('second page reported errors during the soak run');
    }
  } catch (error) {
    failure = error;
    emit('error', {
      operation: 'a7_10_soak',
      result: 'failed',
      detail: { message: errorMessage(error) },
    });
    throw error;
  } finally {
    if (secondPage !== null) {
      await secondPage.close().catch(() => undefined);
    }
    if (secondContext !== null) {
      await secondContext.close().catch(() => undefined);
    }
    const result: BrowserResult = {
      schema_version: 1,
      run_id: runId,
      case_id: 'A7-10',
      status: failure === null ? 'PASSED' : 'FAILED',
      requested_duration_ms: durationMs,
      observation_elapsed_ms: observationElapsedMs,
      cycles_started: cyclesStarted,
      cycles_completed: cyclesCompleted,
      browser_version: browserVersion,
      second_page_task_posts: secondTaskPostCount,
      blocked_second_page_reconnects: blockedSecondPageReconnects,
      page_errors: pageErrors,
      task_categories: buckets,
      error: failure === null ? null : errorMessage(failure),
      finished_at_utc: new Date().toISOString(),
    };
    writeFileSync(resultPath, `${JSON.stringify(result, null, 2)}\n`, 'utf8');
  }
});
