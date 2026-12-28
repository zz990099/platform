import { describe, expect, it } from 'vitest';

import type { TaskStatus } from '../api/types';
import type { DeviceRecord } from '../state/deviceMerge';
import {
  connectionLabel,
  deviceFrameLabel,
  deviceStateLabel,
  formatJsonObject,
  resourceLabel,
  taskMatchesFilter,
  taskStatusColor,
} from './labels';

function deviceRecord(overrides: Partial<DeviceRecord> = {}): DeviceRecord {
  return {
    device_id: 'UAV-001',
    description: null,
    state: null,
    lastKnownPose: null,
    stateError: null,
    stateStale: false,
    resource: { status: 'UNKNOWN' },
    resourceError: null,
    resourceStale: false,
    frameConflict: false,
    needsCatalogRefresh: false,
    needsStateRequery: false,
    ...overrides,
  };
}

describe('workbench labels and view filters', () => {
  it('distinguishes connection, device, frame, and resource states', () => {
    expect(connectionLabel('synced')).toBe('已同步');
    expect(connectionLabel('connecting')).toBe('连接中');
    expect(connectionLabel('unsynced')).toBe('未同步（只读）');

    expect(deviceStateLabel(deviceRecord())).toBe('状态未知');
    expect(
      deviceStateLabel(
        deviceRecord({ stateError: { code: 'BAD', message: 'bad' }, stateStale: true }),
      ),
    ).toBe('状态读取失败');
    expect(deviceStateLabel(deviceRecord({ stateStale: true }))).toBe('状态过期');
    expect(
      deviceStateLabel(
        deviceRecord({
          state: { device_id: 'UAV-001', connected: true },
        }),
      ),
    ).toBe('在线');
    expect(
      deviceStateLabel(
        deviceRecord({
          state: { device_id: 'UAV-001', connected: false },
        }),
      ),
    ).toBe('离线');

    expect(deviceFrameLabel(deviceRecord())).toBe('无定位');
    expect(
      deviceFrameLabel(
        deviceRecord({
          state: {
            device_id: 'UAV-001',
            connected: true,
            pose: {
              position: { local: { frame_id: 'map2', x: 0, y: 0, z: 0 } },
            },
          },
        }),
      ),
    ).toBe('map2');
    expect(
      deviceFrameLabel(
        deviceRecord({
          state: {
            device_id: 'UAV-001',
            connected: true,
            pose: {
              position: { geo: { latitude: 31, longitude: 121, altitude: 0 } },
            },
          },
        }),
      ),
    ).toBe('地理坐标');

    expect(resourceLabel('FREE')).toBe('资源空闲');
    expect(resourceLabel('OCCUPIED')).toBe('资源占用');
    expect(resourceLabel('UNKNOWN')).toBe('占用未知');
  });

  it('maps task status colors and filters', () => {
    const colors: Record<TaskStatus, string> = {
      PENDING: 'default',
      RUNNING: 'processing',
      CANCELING: 'warning',
      SUCCEEDED: 'success',
      FAILED: 'error',
      CANCELED: 'default',
      UNKNOWN: 'warning',
    };
    for (const [status, color] of Object.entries(colors) as [
      TaskStatus,
      ReturnType<typeof taskStatusColor>,
    ][]) {
      expect(taskStatusColor(status)).toBe(color);
    }
    expect(taskMatchesFilter('RUNNING', 'all')).toBe(true);
    expect(taskMatchesFilter('RUNNING', 'active')).toBe(true);
    expect(taskMatchesFilter('SUCCEEDED', 'terminal')).toBe(true);
    expect(taskMatchesFilter('UNKNOWN', 'unknown')).toBe(true);
    expect(taskMatchesFilter('FAILED', 'active')).toBe(false);
    expect(formatJsonObject(null)).toBe('暂无');
    expect(formatJsonObject({ value: 1 })).toContain('"value": 1');
  });
});
