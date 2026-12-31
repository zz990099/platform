import { describe, expect, it } from 'vitest';

import type { TaskTypeInfo } from '../api/types';
import { FrameGraph } from '../geometry/frameGraph';
import type { DeviceRecord } from '../state/deviceMerge';
import { framesFixture, makeDeviceState, taskTypesFixture } from '../test/fixtures';
import {
  deviceNavigationDisabledReason,
  findTaskUI,
  resolveTaskAvailability,
  TASK_UI_REGISTRY,
} from './registry';

const frameGraph = FrameGraph.fromGateway(framesFixture);

function deviceRecord(overrides: Partial<DeviceRecord> = {}): DeviceRecord {
  const state = makeDeviceState();
  return {
    device_id: 'UAV-001',
    description: {
      device_id: 'UAV-001',
      name: '模拟无人机',
      device_type: 'uav',
      adapter_name: 'mock',
      supported_actions: ['navigation/navigate'],
      supported_services: [],
      supported_events: [],
    },
    state,
    lastKnownPose: state.pose ?? null,
    stateError: null,
    stateStale: false,
    resource: { status: 'FREE' },
    resourceError: null,
    resourceStale: false,
    frameConflict: false,
    needsCatalogRefresh: false,
    needsStateRequery: false,
    ...overrides,
  };
}

function taskType(overrides: Partial<TaskTypeInfo> = {}): TaskTypeInfo {
  return {
    task_type: 'move_to',
    display_name: '前往目标位置',
    description: '导航',
    params_type: 'command_platform.builtin_tasks.v1.MoveToParams',
    feedback_type: 'command_platform.devices.v1.NavigateFeedback',
    result_type: 'command_platform.devices.v1.NavigateResult',
    ...overrides,
  };
}

describe('TaskUIRegistry and availability intersection', () => {
  it('registers move_to with its required action and contract names', () => {
    expect(TASK_UI_REGISTRY).toHaveLength(1);
    expect(findTaskUI('move_to')).toMatchObject({
      taskType: 'move_to',
      requiredActions: ['navigation/navigate'],
    });
    expect(findTaskUI('unknown')).toBeUndefined();
    expect(resolveTaskAvailability('move_to', taskTypesFixture, deviceRecord())).toMatchObject({
      entry: expect.objectContaining({ taskType: 'move_to' }),
      reason: null,
    });
  });

  it('rejects unloaded, unregistered, and frontend-missing task types', () => {
    expect(resolveTaskAvailability('move_to', undefined, deviceRecord())).toEqual({
      entry: null,
      info: null,
      reason: '任务类型尚未加载',
    });
    expect(resolveTaskAvailability('move_to', { types: [] }, deviceRecord())).toMatchObject({
      entry: null,
      reason: '后端未登记该任务类型',
    });
    expect(
      resolveTaskAvailability(
        'future_task',
        { types: [taskType({ task_type: 'future_task' })] },
        deviceRecord(),
      ),
    ).toMatchObject({ entry: null, reason: '前端没有对应表单' });
  });

  it('rejects mismatched payload contracts and unsupported devices', () => {
    for (const mismatch of [
      taskType({ params_type: 'example.Params' }),
      taskType({ feedback_type: 'example.Feedback' }),
      taskType({ result_type: 'example.Result' }),
    ]) {
      expect(
        resolveTaskAvailability('move_to', { types: [mismatch] }, deviceRecord()),
      ).toMatchObject({ entry: null, reason: '任务契约不匹配' });
    }

    expect(
      resolveTaskAvailability('move_to', taskTypesFixture, deviceRecord({ description: null })),
    ).toMatchObject({ entry: null, reason: '设备目录待确认' });

    const unsupported = deviceRecord();
    if (unsupported.description !== null) {
      unsupported.description = { ...unsupported.description, supported_actions: [] };
    }
    expect(resolveTaskAvailability('move_to', taskTypesFixture, unsupported)).toMatchObject({
      entry: null,
      reason: '设备不支持 navigation/navigate',
    });
  });

  it('reports every runtime navigation disabled reason', () => {
    const device = deviceRecord();
    expect(deviceNavigationDisabledReason(device, frameGraph, 'synced')).toBeNull();
    expect(deviceNavigationDisabledReason(device, frameGraph, 'unsynced')).toBe('连接未同步');
    expect(
      deviceNavigationDisabledReason(
        deviceRecord({ stateError: { code: 'BAD', message: 'bad' } }),
        frameGraph,
        'synced',
      ),
    ).toBe('设备状态待确认');
    expect(
      deviceNavigationDisabledReason(deviceRecord({ frameConflict: true }), frameGraph, 'synced'),
    ).toBe('设备状态待确认');
    expect(
      deviceNavigationDisabledReason(deviceRecord({ stateStale: true }), frameGraph, 'synced'),
    ).toBe('设备状态待确认');
    expect(
      deviceNavigationDisabledReason(
        deviceRecord({ needsStateRequery: true }),
        frameGraph,
        'synced',
      ),
    ).toBe('设备状态待确认');
    expect(
      deviceNavigationDisabledReason(deviceRecord({ description: null }), frameGraph, 'synced'),
    ).toBe('设备目录待确认');
    expect(
      deviceNavigationDisabledReason(
        deviceRecord({ needsCatalogRefresh: true }),
        frameGraph,
        'synced',
      ),
    ).toBe('设备目录待确认');
    expect(
      deviceNavigationDisabledReason(
        deviceRecord({
          state: makeDeviceState({ connected: false }),
        }),
        frameGraph,
        'synced',
      ),
    ).toBe('设备离线');
    expect(
      deviceNavigationDisabledReason(
        deviceRecord({
          state: makeDeviceState({
            pose: { position: { geo: { latitude: 31, longitude: 121, altitude: 0 } } },
          }),
        }),
        frameGraph,
        'synced',
      ),
    ).toBe('缺少有效局部位姿');
    expect(deviceNavigationDisabledReason(device, null, 'synced')).toBe('空间配置不可用');
    expect(deviceNavigationDisabledReason(deviceRecord(), frameGraph, 'connecting')).toBe(
      '连接未同步',
    );
  });
});
