import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import type { DeviceBase, Pose } from '../api/types';
import type { DeviceRecord } from '../state/deviceMerge';
import type { TaskRecord } from '../state/taskMerge';
import { finishedTaskFixture, makeDeviceState } from '../test/fixtures';
import { DetailsPanel } from './DetailsPanel';

function taskRecord(overrides: Partial<TaskRecord> = {}): TaskRecord {
  return {
    summary: finishedTaskFixture.summary,
    params: { device_id: 'UAV-001', speed_mps: 1 },
    paramsError: null,
    result: { remaining_distance_m: 0 },
    resultError: null,
    detailRevision: finishedTaskFixture.summary.revision,
    detailStale: false,
    ...overrides,
  };
}

function deviceRecord(overrides: Partial<DeviceRecord> = {}): DeviceRecord {
  return {
    device_id: 'UAV-001',
    description: {
      device_id: 'UAV-001',
      name: '模拟无人机',
      device_type: 'uav',
      adapter_name: 'fleet_a',
      supported_actions: ['navigation/navigate'],
      supported_services: [],
      supported_events: [],
    },
    state: makeDeviceState(),
    lastKnownPose: makeDeviceState().pose ?? null,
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

describe('DetailsPanel', () => {
  it('renders empty and unavailable-task states', () => {
    const { rerender } = render(
      <DetailsPanel
        connectionStatus="synced"
        device={undefined}
        task={undefined}
        unavailableTaskId={null}
        taskDetailError={null}
      />,
    );
    expect(screen.getByText('选择设备或任务查看详情')).toBeInTheDocument();

    rerender(
      <DetailsPanel
        connectionStatus="synced"
        device={undefined}
        task={undefined}
        unavailableTaskId="task-404"
        taskDetailError={null}
      />,
    );
    expect(screen.getByText('任务 task-404 已不可用或已过期')).toBeInTheDocument();
  });

  it('renders task diagnostics, stale detail, payloads, and missing payload states', () => {
    const { rerender } = render(
      <DetailsPanel
        connectionStatus="synced"
        device={undefined}
        task={taskRecord({
          detailStale: true,
          paramsError: { code: 'NO_PARAMS', message: '参数不可用' },
          resultError: { code: 'NO_RESULT', message: '结果不可用' },
          params: null,
          result: null,
        })}
        unavailableTaskId={null}
        taskDetailError="详情读取失败"
      />,
    );
    expect(screen.getByText('详情读取失败')).toBeInTheDocument();
    expect(screen.getByText('详情版本落后，等待下次核实')).toBeInTheDocument();
    expect(screen.getByText('参数不可用')).toBeInTheDocument();
    expect(screen.getByText('结果不可用')).toBeInTheDocument();

    rerender(
      <DetailsPanel
        connectionStatus="synced"
        device={undefined}
        task={taskRecord({ params: null, result: null })}
        unavailableTaskId={null}
        taskDetailError={null}
      />,
    );
    expect(screen.getAllByText('暂无')).toHaveLength(2);
  });

  it('renders device alerts, stale/conflict tags, and raw local coordinates', () => {
    const { rerender } = render(
      <DetailsPanel
        connectionStatus="unsynced"
        device={deviceRecord({
          stateError: { code: 'STATE_ERROR', message: '状态读取失败原因' },
          stateStale: true,
          frameConflict: true,
          resourceError: { code: 'RESOURCE_ERROR', message: '占用读取失败' },
          resource: { status: 'UNKNOWN' },
        })}
        task={undefined}
        unavailableTaskId={null}
        taskDetailError={null}
      />,
    );
    expect(screen.getByText('连接未同步：仅可查看已有快照')).toBeInTheDocument();
    expect(screen.getByText('状态读取失败原因')).toBeInTheDocument();
    expect(screen.getByText('同一观测时间存在不同 Frame，定位已暂停')).toBeInTheDocument();
    expect(screen.getByText('状态已过期')).toBeInTheDocument();
    expect(screen.getByText('map2 (10, 5, 0) m')).toBeInTheDocument();
    expect(screen.getByText('占用查询失败，资源状态为 UNKNOWN')).toBeInTheDocument();

    const geoPose: Pose = {
      position: { geo: { latitude: 31, longitude: 121, altitude: 0 } },
    };
    const incompleteDescription: DeviceBase = {
      device_id: 'ORPHAN-001',
      name: '待确认设备',
      device_type: 'unknown',
      adapter_name: 'none',
      supported_actions: [],
      supported_services: [],
      supported_events: [],
    };
    rerender(
      <DetailsPanel
        connectionStatus="synced"
        device={deviceRecord({
          device_id: 'ORPHAN-001',
          description: incompleteDescription,
          state: makeDeviceState({ pose: geoPose }),
          resource: { status: 'UNKNOWN' },
        })}
        task={undefined}
        unavailableTaskId={null}
        taskDetailError={null}
      />,
    );
    expect(screen.getByText('地理坐标')).toBeInTheDocument();
    expect(screen.getByText('无原始局部定位')).toBeInTheDocument();
    expect(screen.getByText('无')).toBeInTheDocument();
    expect(screen.getByText('占用未知')).toBeInTheDocument();

    rerender(
      <DetailsPanel
        connectionStatus="synced"
        device={deviceRecord({ description: null, state: null })}
        task={undefined}
        unavailableTaskId={null}
        taskDetailError={null}
      />,
    );
    expect(screen.getByText('目录待确认')).toBeInTheDocument();
    expect(screen.getAllByText('未知')).toHaveLength(2);
  });
});
