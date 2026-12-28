import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { expect, test, type Page, type Route, type WebSocketRoute } from '@playwright/test';

import type {
  DeviceState,
  DevicesResponse,
  FramesResponse,
  TaskInfo,
  TaskListResponse,
  TaskTypesResponse,
} from '../src/api/types';

interface TaskFixtureDocument {
  list_types_response: TaskTypesResponse;
  list_response: TaskListResponse;
  finished_task_response: TaskInfo;
}

interface DeviceFixtureDocument {
  list_response: DevicesResponse;
  detail_responses: Record<string, DevicesResponse['devices'][number]>;
}

const fixtureRoot = resolve(dirname(fileURLToPath(import.meta.url)), '../../tests/fixtures/web');
const GREEN = [52, 211, 153] as const;

function readFixture<T>(filename: string): T {
  return JSON.parse(readFileSync(resolve(fixtureRoot, filename), 'utf8')) as T;
}

function jsonResponse(route: Route, status: number, body: unknown): Promise<void> {
  return route.fulfill({
    status,
    contentType: 'application/json',
    body: JSON.stringify(body),
  });
}

class MockGateway {
  public readonly frames = readFixture<FramesResponse>('frames.json');
  public readonly devices = readFixture<DeviceFixtureDocument>('devices.json').list_response;
  public readonly deviceDetails =
    readFixture<DeviceFixtureDocument>('devices.json').detail_responses;
  public readonly taskTypes = readFixture<TaskFixtureDocument>('tasks.json').list_types_response;
  public readonly taskList = readFixture<TaskFixtureDocument>('tasks.json').list_response;
  public readonly finishedTask =
    readFixture<TaskFixtureDocument>('tasks.json').finished_task_response;
  public readonly taskPostCount = { value: 0 };
  private activeSocket: WebSocketRoute | null = null;
  private sendReadyOnConnect = true;

  public async install(page: Page): Promise<void> {
    await page.route(
      (url) => url.pathname.startsWith('/api/v1/'),
      async (route) => this.handleHttp(route),
    );
    await page.routeWebSocket(
      (url) => url.pathname === '/api/v1/events',
      (socket) => {
        this.activeSocket = socket;
        if (this.sendReadyOnConnect) {
          socket.send(JSON.stringify({ type: 'ready', data: {} }));
        }
      },
    );
  }

  public emitDeviceState(state: DeviceState): void {
    if (this.activeSocket === null) {
      throw new Error('websocket route is not connected');
    }
    this.activeSocket.send(JSON.stringify({ type: 'device.state', data: state }));
  }

  public async disconnect(): Promise<void> {
    this.sendReadyOnConnect = false;
    const socket = this.activeSocket;
    if (socket === null) {
      throw new Error('websocket route is not connected');
    }
    await socket.close({ code: 1011, reason: 'e2e disconnect' });
  }

  private async handleHttp(route: Route): Promise<void> {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();

    if (url.pathname === '/api/v1/tasks' && method === 'POST') {
      this.taskPostCount.value += 1;
      await jsonResponse(route, 202, this.finishedTask);
      return;
    }

    if (method !== 'GET') {
      await jsonResponse(route, 405, { code: 'METHOD_NOT_ALLOWED', message: 'unsupported' });
      return;
    }

    if (url.pathname === '/api/v1/frames') {
      await jsonResponse(route, 200, this.frames);
      return;
    }
    if (url.pathname === '/api/v1/devices') {
      await jsonResponse(route, 200, this.devices);
      return;
    }
    if (url.pathname.startsWith('/api/v1/devices/')) {
      const deviceId = decodeURIComponent(url.pathname.slice('/api/v1/devices/'.length));
      const device =
        this.devices.devices.find((entry) => entry.device_id === deviceId) ??
        this.deviceDetails[deviceId];
      if (device === undefined) {
        await jsonResponse(route, 404, { code: 'DEVICE_NOT_FOUND', message: 'device not found' });
        return;
      }
      await jsonResponse(route, 200, device);
      return;
    }
    if (url.pathname === '/api/v1/task-types') {
      await jsonResponse(route, 200, this.taskTypes);
      return;
    }
    if (url.pathname === '/api/v1/tasks') {
      await jsonResponse(route, 200, this.taskList);
      return;
    }
    if (url.pathname.startsWith('/api/v1/tasks/')) {
      const taskId = decodeURIComponent(url.pathname.slice('/api/v1/tasks/'.length));
      await jsonResponse(route, 200, {
        ...this.finishedTask,
        summary: { ...this.finishedTask.summary, task_id: taskId },
      });
      return;
    }

    await jsonResponse(route, 404, {
      code: 'NOT_FOUND',
      message: `unexpected request ${url.pathname}`,
    });
  }
}

function deviceList(page: Page) {
  return page.locator('section[aria-label="设备列表"]');
}

function detailsPanel(page: Page) {
  return page.locator('section[aria-label="设备详情"]');
}

function canvas(page: Page) {
  return page.locator('.canvas-surface canvas').first();
}

async function readScale(page: Page): Promise<number> {
  const text = await page.locator('.canvas-readout').textContent();
  const match = /·\s+([0-9]+(?:\.[0-9]+)?)\s+px\/m/.exec(text ?? '');
  if (match?.[1] === undefined) {
    throw new Error(`scale readout missing: ${text ?? ''}`);
  }
  return Number(match[1]);
}

async function expectVisibleInFrame(page: Page, visible: number, hidden: number): Promise<void> {
  const list = deviceList(page);
  await expect(list.getByText('当前系可见', { exact: true })).toHaveCount(visible);
  await expect(list.getByText('当前系不可见', { exact: true })).toHaveCount(hidden);
}

async function switchFrame(page: Page, frameId: string): Promise<void> {
  await page.getByLabel('切换视图').selectOption(frameId);
  await expect(page.getByTestId('current-frame')).toHaveText(frameId);
}

function parseDraftChip(text: string | null): { frame: string; x: number; y: number; z: number } {
  const match = /^预览 (.+?) \(([-0-9.]+), ([-0-9.]+), ([-0-9.]+)\) m$/.exec(text ?? '');
  if (
    match?.[1] === undefined ||
    match[2] === undefined ||
    match[3] === undefined ||
    match[4] === undefined
  ) {
    throw new Error(`draft chip format unexpected: ${text ?? ''}`);
  }
  return {
    frame: match[1],
    x: Number(match[2]),
    y: Number(match[3]),
    z: Number(match[4]),
  };
}

async function draftChip(page: Page) {
  return parseDraftChip(await page.locator('.canvas-draft-chip').textContent());
}

async function arrowDirection(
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
    { u: center.u, v: center.v, target: GREEN },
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

test('G02/W01 shows three views, cross-frame details, upward map1 arrow, and independent viewports', async ({
  page,
}, testInfo) => {
  const gateway = new MockGateway();
  await gateway.install(page);
  await page.goto('/');

  await expect(page.getByTestId('connection-status')).toHaveText('已同步');
  await expect(deviceList(page).getByText('模拟无人机')).toBeVisible();
  await expect(page.getByTestId('current-frame')).toHaveText('map1');
  await expectVisibleInFrame(page, 2, 1);

  await page.getByRole('button', { name: '显示全部' }).click();
  const stageBox = await canvas(page).boundingBox();
  if (stageBox === null) {
    throw new Error('canvas stage is not visible');
  }
  const scale = Math.min(
    (stageBox.width - 48 * 2) / (95 - 10),
    (stageBox.height - 48 * 2) / (30 - 10),
    200,
  );
  const uavScreen = {
    u: stageBox.width / 2 + scale * (95 - (10 + 95) / 2),
    v: stageBox.height / 2 - scale * (30 - (10 + 30) / 2),
  };
  await page.mouse.click(stageBox.x + uavScreen.u, stageBox.y + uavScreen.v);
  const details = detailsPanel(page);
  await expect(details.getByText('map2 (10, 5, 0) m')).toBeVisible();
  await expect(details.getByText('map1 (95.00, 30.00, 5.00) m')).toBeVisible();
  await expect(details.getByText('90.0°')).toBeVisible();
  await expect(page.getByTestId('current-frame')).toHaveText('map1');
  await expect.poll(() => arrowDirection(page, { u: uavScreen.u, v: uavScreen.v })).toBe('up');
  await testInfo.attach('w01-map1-uav-arrow-up.png', {
    body: await page.screenshot(),
    contentType: 'image/png',
  });

  const map1Scale = await readScale(page);
  await switchFrame(page, 'map2');
  await expectVisibleInFrame(page, 2, 1);
  await deviceList(page)
    .getByRole('button', { name: /地面机器人/ })
    .click();
  await expect(details.getByText('map2 (-10.00, 90.00, -5.00) m')).toBeVisible();
  await expect(details.getByText('-90.0°')).toBeVisible();

  const canvasBox = await canvas(page).boundingBox();
  if (canvasBox === null) {
    throw new Error('map2 canvas stage is not visible');
  }
  const map2ScaleBeforeZoom = await readScale(page);
  await page.mouse.move(canvasBox.x + canvasBox.width / 2, canvasBox.y + canvasBox.height / 2);
  await page.mouse.wheel(0, -180);
  await expect.poll(() => readScale(page)).toBeGreaterThan(map2ScaleBeforeZoom);
  const zoomedMap2Scale = await readScale(page);

  await switchFrame(page, 'map1');
  await expectVisibleInFrame(page, 2, 1);
  expect(await readScale(page)).toBeCloseTo(map1Scale, 2);
  await switchFrame(page, 'map2');
  expect(await readScale(page)).toBeCloseTo(zoomedMap2Scale, 2);

  await switchFrame(page, 'map3');
  await expectVisibleInFrame(page, 1, 2);
  await switchFrame(page, 'map1');
  await deviceList(page)
    .getByRole('button', { name: /模拟机器狗/ })
    .click();
  await expect(page.getByTestId('current-frame')).toHaveText('map3');
  await expectVisibleInFrame(page, 1, 2);
});

test('G07/W03 anchors zoom at cursor, ignores drags for picking, and invalidates drafts', async ({
  page,
}) => {
  const gateway = new MockGateway();
  await gateway.install(page);
  await page.goto('/');

  await expect(page.getByTestId('connection-status')).toHaveText('已同步');
  await switchFrame(page, 'map2');
  await deviceList(page)
    .getByRole('button', { name: /模拟无人机/ })
    .click();
  await page.getByRole('button', { name: '在原始 Frame 选点' }).click();

  const canvasBox = await canvas(page).boundingBox();
  if (canvasBox === null) {
    throw new Error('canvas stage is not visible');
  }
  const anchor = {
    x: canvasBox.x + canvasBox.width * 0.3,
    y: canvasBox.y + canvasBox.height * 0.65,
  };
  const center = {
    x: canvasBox.x + canvasBox.width * 0.5,
    y: canvasBox.y + canvasBox.height * 0.5,
  };

  await page.mouse.click(anchor.x, anchor.y);
  const beforeZoom = await draftChip(page);
  const scaleBeforeZoom = await readScale(page);

  await page.mouse.move(anchor.x, anchor.y);
  await page.mouse.wheel(0, -180);
  await expect.poll(() => readScale(page)).toBeGreaterThan(scaleBeforeZoom);
  await page.mouse.click(anchor.x, anchor.y);
  const afterZoom = await draftChip(page);
  expect(afterZoom.frame).toBe('map2');
  expect(Math.abs(afterZoom.x - beforeZoom.x)).toBeLessThanOrEqual(0.011);
  expect(Math.abs(afterZoom.y - beforeZoom.y)).toBeLessThanOrEqual(0.011);
  expect(afterZoom.z).toBe(0);

  await page.getByRole('button', { name: '取消选点' }).click();
  await page.getByRole('button', { name: '在原始 Frame 选点' }).click();
  await page.mouse.move(anchor.x, anchor.y);
  await page.mouse.down();
  await page.mouse.move(anchor.x + 80, anchor.y + 40, { steps: 8 });
  await page.mouse.up();
  await expect(page.locator('.canvas-draft-chip')).toHaveCount(0);

  await page.mouse.click(center.x, center.y);
  const picked = await draftChip(page);
  expect(picked).toMatchObject({ frame: 'map2', z: 0 });

  gateway.emitDeviceState({
    device_id: 'UAV-001',
    connected: true,
    observed_at: '2026-12-26T10:00:05Z',
    pose: {
      position: { local: { frame_id: 'map2', x: 12, y: 6, z: 0 } },
      orientation: { x: 0, y: 0, z: 0, w: 1 },
    },
  });
  await expect(detailsPanel(page).getByText(/map2 \(12\.00, 6\.00, 0\.00\) m/)).toBeVisible();
  expect(await draftChip(page)).toEqual(picked);

  await switchFrame(page, 'map1');
  await expect(page.getByText('视图已切换，选点草稿已失效')).toBeVisible();
  await switchFrame(page, 'map2');
  await page.getByRole('button', { name: '在原始 Frame 选点' }).click();
  await page.mouse.click(center.x, center.y);
  await expect(page.locator('.canvas-draft-chip')).toBeVisible();

  gateway.emitDeviceState({
    device_id: 'UAV-001',
    connected: false,
    observed_at: '2026-12-26T10:00:10Z',
    pose: {
      position: { local: { frame_id: 'map2', x: 12, y: 6, z: 0 } },
      orientation: { x: 0, y: 0, z: 0, w: 1 },
    },
  });
  await expect(page.getByText('设备已离线，选点草稿已失效')).toBeVisible();

  gateway.emitDeviceState({
    device_id: 'UAV-001',
    connected: true,
    observed_at: '2026-12-26T10:00:20Z',
    pose: {
      position: { local: { frame_id: 'map2', x: 12, y: 6, z: 0 } },
      orientation: { x: 0, y: 0, z: 0, w: 1 },
    },
  });
  await expect(page.getByRole('button', { name: '在原始 Frame 选点' })).toBeEnabled();
  await page.getByRole('button', { name: '在原始 Frame 选点' }).click();
  await page.mouse.click(center.x, center.y);
  await expect(page.locator('.canvas-draft-chip')).toBeVisible();

  await gateway.disconnect();
  await expect(page.getByTestId('connection-status')).toHaveText('未同步（只读）');
  await expect(page.getByText('连接未同步，选点草稿已失效')).toBeVisible();
  expect(gateway.taskPostCount.value).toBe(0);
});
