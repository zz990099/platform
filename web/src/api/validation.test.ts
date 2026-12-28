import { describe, expect, it } from 'vitest';

import {
  deviceStateEventFixture,
  devicesFixture,
  framesFixture,
  taskListFixture,
  taskTypesFixture,
} from '../test/fixtures';
import {
  PayloadValidationError,
  parseDeviceState,
  parseDevicesResponse,
  parseErrorResponse,
  parseFramesResponse,
  parseGatewayEvent,
  parseJsonObject,
  parseTaskInfo,
  parseTaskListResponse,
  parseTaskSummary,
  parseTaskTypesResponse,
} from './validation';

describe('gateway payload validation', () => {
  it('parses shared frames, devices, tasks, and event fixtures', () => {
    expect(framesFixture.default_frame).toBe('map1');
    expect(devicesFixture.devices).toHaveLength(3);
    expect(taskTypesFixture.types[0]?.task_type).toBe('move_to');
    expect(taskListFixture.tasks[0]?.revision).toBe('9007199254740993');
    expect(deviceStateEventFixture.data.device_id).toBe('UAV-001');
    expect(parseGatewayEvent({ type: 'ready', data: {} })).toEqual({
      type: 'ready',
      data: {},
    });
    expect(parseErrorResponse({ code: 'BUSY', message: 'busy', field: 'task_id' })).toEqual({
      code: 'BUSY',
      message: 'busy',
      field: 'task_id',
    });
  });

  it('parses optional presence, geo positions, and both task payload branches', () => {
    const geoState = parseDeviceState({
      device_id: 'ROBOT-001',
      connected: false,
      pose: {
        position: {
          geo: { latitude: 31, longitude: 121, altitude: 2 },
        },
        orientation_error: { code: 'INVALID_ORIENTATION', message: 'invalid' },
      },
    });
    expect(geoState.pose?.position).toEqual({
      geo: { latitude: 31, longitude: 121, altitude: 2 },
    });
    expect(geoState.pose?.orientation_error?.code).toBe('INVALID_ORIENTATION');

    const degraded = parseTaskInfo({
      summary: parseTaskSummary({
        task_id: 'task-1',
        task_type: 'move_to',
        status: 'UNKNOWN',
        revision: '10',
        feedback_error: {
          code: 'PAYLOAD_UNAVAILABLE',
          message: 'not installed',
          type_name: 'future.Feedback',
        },
      }),
      params_error: {
        code: 'PAYLOAD_UNAVAILABLE',
        message: 'not installed',
        type_name: 'future.Params',
      },
      result_error: { code: 'PAYLOAD_UNAVAILABLE', message: 'not installed' },
    });
    expect(degraded.params_error?.type_name).toBe('future.Params');
    expect(degraded.result_error?.message).toBe('not installed');
  });

  it('rejects malformed JSON-like payloads and unknown event types', () => {
    expect(() => parseJsonObject({ bad: Number.POSITIVE_INFINITY })).toThrow(
      PayloadValidationError,
    );
    expect(() => parseJsonObject({ bad: undefined })).toThrow(PayloadValidationError);
    expect(() => parseGatewayEvent({ type: 'ready', data: [] })).toThrow(PayloadValidationError);
    expect(() => parseGatewayEvent({ type: 'unknown', data: {} })).toThrow(PayloadValidationError);
    expect(() => parseGatewayEvent('not-an-object')).toThrow(PayloadValidationError);
    expect(() => parseDeviceState({ device_id: '', connected: true })).toThrow(
      PayloadValidationError,
    );
  });

  it('rejects invalid numeric, position, and resource combinations', () => {
    expect(() =>
      parseDeviceState({
        device_id: 'UAV-001',
        connected: true,
        battery_percent: 'bad',
      }),
    ).toThrow(PayloadValidationError);
    expect(() =>
      parseDeviceState({
        device_id: 'UAV-001',
        connected: true,
        pose: {
          position: {
            local: { frame_id: 'map1', x: 0, y: 0, z: 0 },
            geo: { latitude: 0, longitude: 0, altitude: 0 },
          },
        },
      }),
    ).toThrow(PayloadValidationError);
    expect(() =>
      parseDeviceState({
        device_id: 'UAV-001',
        connected: true,
        pose: {
          position: { local: { frame_id: 'map1', x: 0, y: 0, z: 0 } },
          orientation: { x: 0, y: 0, z: 0, w: 1 },
          orientation_error: { code: 'BAD', message: 'bad' },
        },
      }),
    ).toThrow(PayloadValidationError);

    const device = devicesFixture.devices[0];
    if (device === undefined) {
      throw new Error('fixture missing');
    }
    expect(() =>
      parseDevicesResponse({
        devices: [
          {
            ...device,
            resource: { status: 'OCCUPIED', owner_task_id: 'task-1' },
          },
        ],
      }),
    ).toThrow(PayloadValidationError);
    expect(() =>
      parseDevicesResponse({
        devices: [
          {
            ...device,
            resource: { status: 'FREE', owner_task_id: 'task-1' },
          },
        ],
      }),
    ).toThrow(PayloadValidationError);
    expect(() =>
      parseDevicesResponse({
        devices: [
          {
            ...device,
            resource: { status: 'BROKEN' },
          },
        ],
      }),
    ).toThrow(PayloadValidationError);
  });

  it('rejects malformed frames, revisions, statuses, and payload pairs', () => {
    expect(() => parseFramesResponse({ default_frame: 'map1', transforms: 'bad' })).toThrow(
      PayloadValidationError,
    );
    expect(() =>
      parseFramesResponse({
        default_frame: 'map1',
        transforms: [
          {
            parent: 'map1',
            child: 'map2',
            translation: { x: 0, y: 0, z: 'bad' },
            rotation: { x: 0, y: 0, z: 0, w: 1 },
          },
        ],
      }),
    ).toThrow(PayloadValidationError);
    expect(() =>
      parseTaskSummary({
        task_id: 'task-1',
        task_type: 'move_to',
        status: 'RUNNING',
        revision: '01',
      }),
    ).toThrow(PayloadValidationError);
    expect(() =>
      parseTaskSummary({
        task_id: 'task-1',
        task_type: 'move_to',
        status: 'BOGUS',
        revision: '1',
      }),
    ).toThrow(PayloadValidationError);
    expect(() =>
      parseTaskInfo({
        summary: {
          task_id: 'task-1',
          task_type: 'move_to',
          status: 'RUNNING',
          revision: '1',
        },
        params: { speed_mps: 1 },
        params_error: { code: 'BAD', message: 'bad' },
      }),
    ).toThrow(PayloadValidationError);
    expect(() => parseTaskListResponse({ tasks: [{ task_id: 'x', revision: '1' }] })).toThrow(
      PayloadValidationError,
    );
    expect(() => parseTaskTypesResponse({ types: 'bad' })).toThrow(PayloadValidationError);
  });
});
