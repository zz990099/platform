import { expect, type Locator, type Page } from '@playwright/test';

import type {
  Device,
  DevicesResponse,
  FramesResponse,
  Resource,
  SubmitTaskRequest,
  TaskFilters,
  TaskInfo,
  TaskListResponse,
  TaskStatus,
  TaskTypesResponse,
} from '../../src/api/types';

const DEVICE_GREEN = [52, 211, 153] as const;

export interface CanvasBox {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface PointerPick {
  world: { frame: string; x: number; y: number; z: number };
  scale: number;
  pixelErrorX: number;
  pixelErrorY: number;
}

export interface FitBounds {
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
}

const INITIAL_MAP2_FIT: FitBounds = {
  minX: -10,
  maxX: 10,
  minY: 5,
  maxY: 90,
};

export interface ParsedSubmitResult {
  requestBody: SubmitTaskRequest;
  taskInfo: TaskInfo;
  status: number;
}

export interface HttpResponse<T> {
  status: number;
  body: T;
}

export function deviceList(page: Page): Locator {
  return page.locator('section[aria-label="设备列表"]');
}

export function detailsPanel(page: Page): Locator {
  return page.locator('section[aria-label="设备详情"]');
}

export function taskDetails(page: Page): Locator {
  return page.locator('section[aria-label="任务详情"]');
}

export function currentFrame(page: Page): Locator {
  return page.getByTestId('current-frame');
}

export function canvasSurface(page: Page): Locator {
  return page.locator('.canvas-surface canvas').first();
}

export function draftChip(page: Page): Locator {
  return page.locator('.canvas-draft-chip');
}

export async function waitSynced(page: Page): Promise<void> {
  await expect(page.getByTestId('connection-status')).toHaveText('已同步');
}

export async function switchFrame(page: Page, frameId: string): Promise<void> {
  await page.getByLabel('切换视图').selectOption(frameId);
  await expect(currentFrame(page)).toHaveText(frameId);
}

export async function readScale(page: Page): Promise<number> {
  const text = await page.locator('.canvas-readout').textContent();
  const match = /·\s+([0-9]+(?:\.[0-9]+)?)\s+px\/m/.exec(text ?? '');
  if (match?.[1] === undefined) {
    throw new Error(`scale readout missing: ${text ?? ''}`);
  }
  return Number(match[1]);
}

export async function expectVisibleInFrame(
  page: Page,
  visible: number,
  hidden: number,
): Promise<void> {
  const list = deviceList(page);
  await expect(list.getByText('当前系可见', { exact: true })).toHaveCount(visible);
  await expect(list.getByText('当前系不可见', { exact: true })).toHaveCount(hidden);
}

export async function getCanvasBox(page: Page): Promise<CanvasBox> {
  const box = await canvasSurface(page).boundingBox();
  if (box === null) {
    throw new Error('canvas stage is not visible');
  }
  return box;
}

export async function arrowDirection(
  page: Page,
  center: { u: number; v: number },
): Promise<'up' | 'down' | 'left' | 'right' | 'missing'> {
  const samples = await page.evaluate(
    ({ u, v, target }) => {
      const canvases = Array.from(
        document.querySelectorAll<HTMLCanvasElement>('.canvas-surface canvas'),
      );
      return canvases.map((element, canvasIndex) => {
        const rect = element.getBoundingClientRect();
        const context = element.getContext('2d');
        if (rect.width <= 0 || rect.height <= 0 || context === null) {
          return { canvasIndex, count: 0, dx: 0, dy: 0 };
        }
        const scaleX = element.width / rect.width;
        const scaleY = element.height / rect.height;
        const scale = Math.min(scaleX, scaleY);
        const centerX = u * scaleX;
        const centerY = v * scaleY;
        const minimumRadius = 13.5 * scale;
        const maximumRadius = 38 * scale;
        const left = Math.max(0, Math.floor(centerX - maximumRadius));
        const top = Math.max(0, Math.floor(centerY - maximumRadius));
        const right = Math.min(element.width, Math.ceil(centerX + maximumRadius));
        const bottom = Math.min(element.height, Math.ceil(centerY + maximumRadius));
        if (right <= left || bottom <= top) {
          return { canvasIndex, count: 0, dx: 0, dy: 0 };
        }

        const image = context.getImageData(left, top, right - left, bottom - top);
        let count = 0;
        let sumX = 0;
        let sumY = 0;
        for (let y = top; y < bottom; y += 1) {
          for (let x = left; x < right; x += 1) {
            const dx = x - centerX;
            const dy = y - centerY;
            const distance = Math.hypot(dx, dy);
            if (distance < minimumRadius || distance > maximumRadius) {
              continue;
            }
            const offset = ((y - top) * (right - left) + (x - left)) * 4;
            if (
              Math.abs((image.data[offset] ?? 0) - target[0]) <= 10 &&
              Math.abs((image.data[offset + 1] ?? 0) - target[1]) <= 10 &&
              Math.abs((image.data[offset + 2] ?? 0) - target[2]) <= 10 &&
              (image.data[offset + 3] ?? 0) >= 128
            ) {
              count += 1;
              sumX += dx / scaleX;
              sumY += dy / scaleY;
            }
          }
        }
        return {
          canvasIndex,
          count,
          dx: count === 0 ? 0 : sumX / count,
          dy: count === 0 ? 0 : sumY / count,
        };
      });
    },
    { u: center.u, v: center.v, target: DEVICE_GREEN },
  );

  const best = samples.reduce(
    (selected, sample) => (sample.count > selected.count ? sample : selected),
    { canvasIndex: -1, count: 0, dx: 0, dy: 0 },
  );
  if (best.count < 8) {
    return 'missing';
  }
  if (best.dy < -5 && Math.abs(best.dx) < 5) {
    return 'up';
  }
  if (best.dy > 5 && Math.abs(best.dx) < 5) {
    return 'down';
  }
  if (best.dx > 5 && Math.abs(best.dy) < 5) {
    return 'right';
  }
  if (best.dx < -5 && Math.abs(best.dy) < 5) {
    return 'left';
  }
  return 'missing';
}

export async function pickMap2Target(
  page: Page,
  targetX = 20,
  targetY = 35,
  bounds: FitBounds = INITIAL_MAP2_FIT,
): Promise<PointerPick> {
  await page.getByRole('button', { name: '显示全部' }).click();
  const box = await getCanvasBox(page);
  const centerX = (bounds.minX + bounds.maxX) / 2;
  const centerY = (bounds.minY + bounds.maxY) / 2;
  const spanX = bounds.maxX - bounds.minX;
  const spanY = bounds.maxY - bounds.minY;
  const horizontalScale = spanX === 0 ? 200 : (box.width - 96) / spanX;
  const verticalScale = spanY === 0 ? 200 : (box.height - 96) / spanY;
  const scale = Math.min(horizontalScale, verticalScale, 200);
  await expect.poll(async () => readScale(page)).toBeCloseTo(scale, 2);
  const u = box.width / 2 + scale * (targetX - centerX);
  const v = box.height / 2 - scale * (targetY - centerY);
  const clickX = Math.round(box.x + u);
  const clickY = Math.round(box.y + v);
  const expectedX = centerX + (clickX - box.x - box.width / 2) / scale;
  const expectedY = centerY - (clickY - box.y - box.height / 2) / scale;
  await page.mouse.click(clickX, clickY);
  await expect(draftChip(page)).toBeVisible();

  const text = await draftChip(page).textContent();
  const match = /^预览 (.+?) \(([-0-9.]+), ([-0-9.]+), ([-0-9.]+)\) m$/.exec(text ?? '');
  if (
    match?.[1] === undefined ||
    match[2] === undefined ||
    match[3] === undefined ||
    match[4] === undefined
  ) {
    throw new Error(`draft chip format unexpected: ${text ?? ''}`);
  }
  const world = {
    frame: match[1],
    x: Number(match[2]),
    y: Number(match[3]),
    z: Number(match[4]),
  };

  const xInput = page.getByLabel('目标 X (m)');
  const yInput = page.getByLabel('目标 Y (m)');
  await xInput.fill(String(targetX));
  await xInput.blur();
  await yInput.fill(String(targetY));
  await yInput.blur();
  return {
    world,
    scale,
    pixelErrorX: Math.abs(world.x - expectedX) * scale,
    pixelErrorY: Math.abs(world.y - expectedY) * scale,
  };
}

export async function beginUavNavigation(page: Page): Promise<void> {
  await deviceList(page)
    .getByRole('button', { name: /UAV-001/ })
    .click();
  await detailsPanel(page).getByRole('button', { name: '开始导航' }).click();
  await expect(currentFrame(page)).toHaveText('map2');
}

export async function submitMoveToFromForm(page: Page): Promise<ParsedSubmitResult> {
  const responsePromise = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST' &&
      new URL(response.url()).pathname === '/api/v1/tasks',
  );
  await page.getByRole('button', { name: '确认发送' }).click();
  const response = await responsePromise;
  const rawBody: unknown = await response.json();
  if (typeof rawBody !== 'object' || rawBody === null) {
    throw new Error('submit response was not a JSON object');
  }
  const rawRequest: unknown = response.request().postDataJSON();
  if (typeof rawRequest !== 'object' || rawRequest === null) {
    throw new Error('submit request body was not a JSON object');
  }
  return {
    requestBody: rawRequest as SubmitTaskRequest,
    taskInfo: rawBody as TaskInfo,
    status: response.status(),
  };
}

export async function submitUavTarget(
  page: Page,
  target: { x?: number; y?: number; speedMps?: number; fit?: FitBounds } = {},
): Promise<{ pick: PointerPick; submit: ParsedSubmitResult }> {
  const x = target.x ?? 20;
  const y = target.y ?? 35;
  const speedMps = target.speedMps ?? 1;
  await beginUavNavigation(page);
  const pick = await pickMap2Target(page, x, y, target.fit);
  await page.getByLabel('速度 (m/s)').fill(String(speedMps));
  const submit = await submitMoveToFromForm(page);
  return { pick, submit };
}

export async function fetchJson<T>(
  page: Page,
  path: string,
  init?: { method?: 'GET' | 'POST'; body?: unknown },
): Promise<HttpResponse<T>> {
  const result = await page.evaluate(
    async ({ requestPath, requestMethod, requestBody }) => {
      const headers: Record<string, string> = { Accept: 'application/json' };
      if (requestBody !== undefined) {
        headers['Content-Type'] = 'application/json';
      }
      const response = await fetch(requestPath, {
        method: requestMethod,
        headers,
        ...(requestBody === undefined ? {} : { body: JSON.stringify(requestBody) }),
      });
      const raw: unknown = await response.json();
      return { status: response.status, body: raw };
    },
    {
      requestPath: path,
      requestMethod: init?.method ?? 'GET',
      requestBody: init?.body,
    },
  );
  return { status: result.status, body: result.body as T };
}

export async function getDevice(page: Page, deviceId: string): Promise<Device> {
  return (await fetchJson<Device>(page, `/api/v1/devices/${encodeURIComponent(deviceId)}`)).body;
}

export async function getTask(page: Page, taskId: string): Promise<TaskInfo> {
  return (await fetchJson<TaskInfo>(page, `/api/v1/tasks/${encodeURIComponent(taskId)}`)).body;
}

export async function listTasks(page: Page, filters: TaskFilters = {}): Promise<TaskListResponse> {
  const query = new URLSearchParams();
  if (filters.status !== undefined) {
    query.set('status', filters.status);
  }
  if (filters.task_type !== undefined) {
    query.set('task_type', filters.task_type);
  }
  if (filters.limit !== undefined) {
    query.set('limit', String(filters.limit));
  }
  const suffix = query.toString();
  return (
    await fetchJson<TaskListResponse>(
      page,
      `/api/v1/tasks${suffix.length === 0 ? '' : `?${suffix}`}`,
    )
  ).body;
}

export async function fetchFrames(page: Page): Promise<FramesResponse> {
  return (await fetchJson<FramesResponse>(page, '/api/v1/frames')).body;
}

export async function fetchDevices(page: Page): Promise<DevicesResponse> {
  return (await fetchJson<DevicesResponse>(page, '/api/v1/devices')).body;
}

export async function fetchTaskTypes(page: Page): Promise<TaskTypesResponse> {
  return (await fetchJson<TaskTypesResponse>(page, '/api/v1/task-types')).body;
}

export async function waitForTaskStatus(
  page: Page,
  taskId: string,
  status: TaskStatus,
  reason?: string,
): Promise<TaskInfo> {
  await expect
    .poll(async () => {
      const task = await getTask(page, taskId);
      return reason === undefined
        ? task.summary.status
        : `${task.summary.status}:${task.summary.reason ?? ''}`;
    })
    .toBe(reason === undefined ? status : `${status}:${reason}`);
  return getTask(page, taskId);
}

export async function waitForResource(
  page: Page,
  deviceId: string,
  expected: Partial<Resource>,
): Promise<Device> {
  await expect.poll(async () => (await getDevice(page, deviceId)).resource).toMatchObject(expected);
  return getDevice(page, deviceId);
}
