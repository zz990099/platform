import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import type { Page, Route, WebSocketRoute } from '@playwright/test';

import type {
  DeviceState,
  DevicesResponse,
  FramesResponse,
  SubmitTaskRequest,
  TaskInfo,
  TaskListResponse,
  TaskSummary,
  TaskTypesResponse,
} from '../../src/api/types';

interface TaskFixtureDocument {
  list_types_response: TaskTypesResponse;
  list_response: TaskListResponse;
  pending_task_response: TaskInfo;
  running_task_response: TaskInfo;
  finished_task_response: TaskInfo;
}

interface DeviceFixtureDocument {
  list_response: DevicesResponse;
  detail_responses: Record<string, DevicesResponse['devices'][number]>;
}

interface MockResponse {
  status: number;
  body: unknown;
}

const fixtureRoot = resolve(dirname(fileURLToPath(import.meta.url)), '../../../tests/fixtures/web');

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

export class MockGateway {
  public readonly frames = readFixture<FramesResponse>('frames.json');
  public readonly devices = readFixture<DeviceFixtureDocument>('devices.json').list_response;
  public readonly deviceDetails =
    readFixture<DeviceFixtureDocument>('devices.json').detail_responses;
  public readonly taskTypes = readFixture<TaskFixtureDocument>('tasks.json').list_types_response;
  public taskList = readFixture<TaskFixtureDocument>('tasks.json').list_response;
  public readonly pendingTask =
    readFixture<TaskFixtureDocument>('tasks.json').pending_task_response;
  public readonly runningTask =
    readFixture<TaskFixtureDocument>('tasks.json').running_task_response;
  public readonly finishedTask =
    readFixture<TaskFixtureDocument>('tasks.json').finished_task_response;
  public readonly verifiedRequestIds: string[] = [];
  public lookupResponse: TaskInfo | null = null;
  public readonly submittedRequests: SubmitTaskRequest[] = [];
  public readonly cancelledTaskIds: string[] = [];
  public readonly refreshedTaskIds: string[] = [];
  public readonly taskDetails = new Map<string, TaskInfo>();
  public readonly submitResponses: MockResponse[] = [];
  public readonly cancelResponses: MockResponse[] = [];
  public readonly refreshResponses: MockResponse[] = [];
  public submitGate: Promise<void> | null = null;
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
    this.sendSocketEvent('device.state', state);
  }

  public emitTaskState(summary: TaskSummary): void {
    this.sendSocketEvent('task.state', summary);
  }

  public async disconnect(): Promise<void> {
    this.sendReadyOnConnect = false;
    const socket = this.activeSocket;
    if (socket === null) {
      throw new Error('websocket route is not connected');
    }
    await socket.close({ code: 1011, reason: 'e2e disconnect' });
  }

  private sendSocketEvent(type: 'device.state' | 'task.state', data: unknown): void {
    if (this.activeSocket === null) {
      throw new Error('websocket route is not connected');
    }
    this.activeSocket.send(JSON.stringify({ type, data }));
  }

  private async handleHttp(route: Route): Promise<void> {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();

    if (url.pathname === '/api/v1/tasks' && method === 'POST') {
      const body = request.postDataJSON() as SubmitTaskRequest;
      this.submittedRequests.push(body);
      const gate = this.submitGate;
      if (gate !== null) {
        await gate;
      }
      const response = this.submitResponses.shift() ?? {
        status: 202,
        body: this.finishedTask,
      };
      await jsonResponse(route, response.status, response.body);
      return;
    }

    const cancelMatch = /^\/api\/v1\/tasks\/([^/]+)\/cancel$/.exec(url.pathname);
    if (cancelMatch !== null && method === 'POST') {
      const taskId = decodeURIComponent(cancelMatch[1] ?? '');
      this.cancelledTaskIds.push(taskId);
      const response = this.cancelResponses.shift() ?? {
        status: 200,
        body: this.withTaskId(this.finishedTask, taskId),
      };
      await jsonResponse(route, response.status, response.body);
      return;
    }

    const refreshMatch = /^\/api\/v1\/tasks\/([^/]+)\/refresh-result$/.exec(url.pathname);
    if (refreshMatch !== null && method === 'POST') {
      const taskId = decodeURIComponent(refreshMatch[1] ?? '');
      this.refreshedTaskIds.push(taskId);
      const response = this.refreshResponses.shift() ?? {
        status: 200,
        body: this.withTaskId(this.finishedTask, taskId),
      };
      await jsonResponse(route, response.status, response.body);
      return;
    }

    if (method === 'GET' && url.pathname.startsWith('/api/v1/tasks/by-request/')) {
      this.verifiedRequestIds.push(url.pathname.slice('/api/v1/tasks/by-request/'.length));
      await jsonResponse(route, this.lookupResponse === null ? 404 : 200, this.lookupResponse);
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
      await jsonResponse(
        route,
        200,
        this.taskDetails.get(taskId) ?? this.withTaskId(this.finishedTask, taskId),
      );
      return;
    }

    await jsonResponse(route, 404, {
      code: 'NOT_FOUND',
      message: `unexpected request ${url.pathname}`,
    });
  }

  private withTaskId(info: TaskInfo, taskId: string): TaskInfo {
    return {
      ...info,
      summary: { ...info.summary, task_id: taskId },
    };
  }
}
