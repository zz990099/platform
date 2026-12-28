import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import type {
  Device,
  DeviceState,
  DeviceStateEvent,
  DevicesResponse,
  FramesResponse,
  TaskInfo,
  TaskListResponse,
  TaskStateEvent,
  TaskSummary,
  TaskTypesResponse,
} from '../api/types';
import {
  parseDevicesResponse,
  parseFramesResponse,
  parseGatewayEvent,
  parseTaskInfo,
  parseTaskListResponse,
  parseTaskTypesResponse,
} from '../api/validation';

const fixtureRoot = resolve(dirname(fileURLToPath(import.meta.url)), '../../../tests/fixtures/web');

function loadJson(name: string): unknown {
  return JSON.parse(readFileSync(resolve(fixtureRoot, name), 'utf8')) as unknown;
}

const rawEvents = loadJson('events.json');
const rawDevices = loadJson('devices.json') as {
  list_response: unknown;
  detail_responses: Record<string, unknown>;
};
const rawFrames = loadJson('frames.json');
const rawTasks = loadJson('tasks.json') as {
  list_types_response: unknown;
  list_response: unknown;
  pending_task_response: unknown;
  running_task_response: unknown;
  finished_task_response: unknown;
  degraded_task_response: unknown;
};

if (!Array.isArray(rawEvents)) {
  throw new Error('events fixture must be an array');
}

const parsedEvents = rawEvents.map((event) => parseGatewayEvent(event));
const deviceFixture = parsedEvents.find((event) => event.type === 'device.state');
const taskRunningFixture = parsedEvents.find(
  (event) => event.type === 'task.state' && event.data.status === 'RUNNING',
);
const taskTerminalFixture = parsedEvents.find(
  (event) => event.type === 'task.state' && event.data.status === 'SUCCEEDED',
);
if (
  deviceFixture?.type !== 'device.state' ||
  taskRunningFixture?.type !== 'task.state' ||
  taskTerminalFixture?.type !== 'task.state'
) {
  throw new Error('required event fixtures are missing');
}

export const deviceStateEventFixture: DeviceStateEvent = deviceFixture;
export const taskRunningEventFixture: TaskStateEvent = taskRunningFixture;
export const taskTerminalEventFixture: TaskStateEvent = taskTerminalFixture;
export const framesFixture: FramesResponse = parseFramesResponse(rawFrames);
export const devicesFixture: DevicesResponse = parseDevicesResponse(rawDevices.list_response);
export const taskTypesFixture: TaskTypesResponse = parseTaskTypesResponse(
  rawTasks.list_types_response,
);
export const taskListFixture: TaskListResponse = parseTaskListResponse(rawTasks.list_response);
export const runningTaskFixture: TaskInfo = parseTaskInfo(rawTasks.running_task_response);
export const finishedTaskFixture: TaskInfo = parseTaskInfo(rawTasks.finished_task_response);

export function deviceDetailFixture(deviceId: string): Device {
  const rawDetail = rawDevices.detail_responses[deviceId];
  if (rawDetail === undefined) {
    throw new Error(`missing detail fixture for ${deviceId}`);
  }
  const parsed = parseDevicesResponse({ devices: [rawDetail] });
  const device = parsed.devices[0];
  if (device === undefined) {
    throw new Error(`detail fixture for ${deviceId} did not parse`);
  }
  return device;
}

export function makeDeviceState(overrides: Partial<DeviceState> = {}): DeviceState {
  return {
    device_id: 'UAV-001',
    connected: true,
    observed_at: '2026-12-26T10:00:00Z',
    pose: {
      position: {
        local: {
          frame_id: 'map2',
          x: 10,
          y: 5,
          z: 0,
        },
      },
      orientation: { x: 0, y: 0, z: 0, w: 1 },
    },
    battery_percent: 88,
    ...overrides,
  };
}

export function makeTaskSummary(overrides: Partial<TaskSummary> = {}): TaskSummary {
  return {
    task_id: '008e305f-858a-40ff-97ca-367535e997e0',
    task_type: 'move_to',
    status: 'RUNNING',
    revision: '9',
    created_at: '2026-12-26T10:00:01Z',
    ...overrides,
  };
}
