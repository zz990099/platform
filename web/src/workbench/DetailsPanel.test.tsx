import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import type { DeviceBase, Pose } from '../api/types';
import { FrameGraph } from '../geometry/frameGraph';
import type { DeviceRecord } from '../state/deviceMerge';
import type { TaskRecord } from '../state/taskMerge';
import {
  finishedTaskFixture,
  framesFixture,
  makeDeviceState,
  taskTypesFixture,
} from '../test/fixtures';
import type { TaskDetailsActions } from '../tasks/TaskDetailsPanel';
import { resolveTaskAvailability, type TaskFormProps } from '../tasks/registry';
import { DetailsPanel, type DetailsPanelProps } from './DetailsPanel';

const frameGraph = FrameGraph.fromGateway(framesFixture);

const defaultTaskActions: TaskDetailsActions = {
  cancelInFlight: false,
  refreshInFlight: false,
  cancelError: null,
  refreshError: null,
  onCancelTask: vi.fn(),
  onRefreshTaskResult: vi.fn(),
};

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

function panelProps(overrides: Partial<DetailsPanelProps> = {}): DetailsPanelProps {
  return {
    connectionStatus: 'synced',
    frameGraph,
    currentFrame: 'map1',
    device: undefined,
    task: undefined,
    relatedDevice: undefined,
    unavailableTaskId: null,
    taskDetailError: null,
    draftInvalidation: null,
    taskForm: null,
    taskActions: {
      ...defaultTaskActions,
      onCancelTask: vi.fn(),
      onRefreshTaskResult: vi.fn(),
    },
    ...overrides,
  };
}

function makeTaskForm(device: DeviceRecord, overrides: Partial<TaskFormProps> = {}): TaskFormProps {
  return {
    device,
    availability: resolveTaskAvailability('move_to', taskTypesFixture, device),
    frameGraph,
    connectionStatus: 'synced',
    draftTarget: null,
    speedInput: '1',
    picking: false,
    submissionInFlight: false,
    submissionError: null,
    pendingSubmission: null,
    onStartPicking: vi.fn(),
    onSetDraftPoint: vi.fn(),
    onSpeedInputChange: vi.fn(),
    onSubmit: vi.fn(),
    onVerifyPending: vi.fn(),
    onDismissPending: vi.fn(),
    ...overrides,
  };
}

describe('DetailsPanel', () => {
  it('renders empty and unavailable-task states', () => {
    const { rerender } = render(<DetailsPanel {...panelProps()} />);
    expect(screen.getByText('选择设备或任务查看详情')).toBeInTheDocument();

    rerender(<DetailsPanel {...panelProps({ unavailableTaskId: 'task-404' })} />);
    expect(screen.getByText('任务 task-404 已不可用或已过期')).toBeInTheDocument();
  });

  it('renders task diagnostics, stale detail, payloads, and projected targets', () => {
    const { rerender } = render(
      <DetailsPanel
        {...panelProps({
          task: taskRecord({
            detailStale: true,
            paramsError: { code: 'NO_PARAMS', message: '参数不可用' },
            resultError: { code: 'NO_RESULT', message: '结果不可用' },
            params: null,
            result: null,
          }),
          taskDetailError: '详情读取失败',
        })}
      />,
    );
    expect(screen.getByText('详情读取失败')).toBeInTheDocument();
    expect(screen.getByText('详情版本落后，等待下次核实')).toBeInTheDocument();
    expect(screen.getByText('参数不可用')).toBeInTheDocument();
    expect(screen.getByText('结果不可用')).toBeInTheDocument();

    rerender(
      <DetailsPanel
        {...panelProps({
          task: taskRecord({
            params: {
              target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
            },
          }),
        })}
      />,
    );
    expect(screen.getByText('map2 (20.00, 35.00, 0.00) m')).toBeInTheDocument();
    expect(screen.getByText('map1 (65.00, 40.00, 5.00) m')).toBeInTheDocument();

    rerender(
      <DetailsPanel
        {...panelProps({
          currentFrame: 'map3',
          task: taskRecord({
            params: {
              target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
            },
          }),
        })}
      />,
    );
    expect(screen.getByText('在 map3 不可见')).toBeInTheDocument();

    rerender(
      <DetailsPanel {...panelProps({ task: taskRecord({ params: null, result: null }) })} />,
    );
    expect(screen.getAllByText('暂无')).toHaveLength(2);
  });

  it('renders device alerts, stale/conflict tags, and raw local coordinates', () => {
    const { rerender } = render(
      <DetailsPanel
        {...panelProps({
          connectionStatus: 'unsynced',
          device: deviceRecord({
            stateError: { code: 'STATE_ERROR', message: '状态读取失败原因' },
            stateStale: true,
            frameConflict: true,
            resourceError: { code: 'RESOURCE_ERROR', message: '占用读取失败' },
            resource: { status: 'UNKNOWN' },
          }),
        })}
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
        {...panelProps({
          device: deviceRecord({
            device_id: 'ORPHAN-001',
            description: incompleteDescription,
            state: makeDeviceState({ pose: geoPose }),
            resource: { status: 'UNKNOWN' },
          }),
        })}
      />,
    );
    expect(screen.getByText('地理坐标')).toBeInTheDocument();
    expect(screen.getByText('无原始局部定位')).toBeInTheDocument();
    expect(screen.getByText('无')).toBeInTheDocument();
    expect(screen.getByText('占用未知')).toBeInTheDocument();

    rerender(
      <DetailsPanel
        {...panelProps({
          device: deviceRecord({ description: null, state: null }),
        })}
      />,
    );
    expect(screen.getByText('目录待确认')).toBeInTheDocument();
    expect(screen.getAllByText('未知')).toHaveLength(2);
  });

  it('shows raw and displayed coordinates, units, and picking controls', () => {
    const onStartPicking = vi.fn();
    const device = deviceRecord();
    const { rerender } = render(
      <DetailsPanel
        {...panelProps({
          device,
          taskForm: makeTaskForm(device, { onStartPicking }),
        })}
      />,
    );
    expect(screen.getByText('map2 (10, 5, 0) m')).toBeInTheDocument();
    expect(screen.getByText('map1 (95.00, 30.00, 5.00) m')).toBeInTheDocument();
    expect(screen.getByText('90.0°')).toBeInTheDocument();
    expect(screen.getByText('位置 m，朝向 deg，高度 z m')).toBeInTheDocument();

    const pickButton = screen.getByRole('button', { name: '开始导航' });
    expect(pickButton).toBeEnabled();
    fireEvent.click(pickButton);
    expect(onStartPicking).toHaveBeenCalledTimes(1);

    rerender(
      <DetailsPanel
        {...panelProps({
          device,
          taskForm: makeTaskForm(device, {
            picking: true,
            draftTarget: {
              deviceId: 'UAV-001',
              frameId: 'map2',
              x: 20,
              y: 35,
              z: 0,
            },
          }),
          draftInvalidation: 'CANCELLED',
        })}
      />,
    );
    expect(screen.getByRole('button', { name: '重新选点' })).toBeEnabled();
    expect(screen.getByText('选点中')).toBeInTheDocument();
    expect(
      screen.getByText('预览目标 map2 (20.00, 35.00, 0.00) m（仅预览，尚未提交）'),
    ).toBeInTheDocument();
    expect(screen.getByText('已取消选点')).toBeInTheDocument();

    rerender(
      <DetailsPanel
        {...panelProps({
          connectionStatus: 'unsynced',
          device,
          taskForm: makeTaskForm(device, { connectionStatus: 'unsynced' }),
        })}
      />,
    );
    expect(screen.getByRole('button', { name: '开始导航' })).toBeDisabled();
    expect(screen.getByText('连接未同步，不能开始选点')).toBeInTheDocument();

    const requeryDevice = deviceRecord({ needsStateRequery: true });
    rerender(
      <DetailsPanel
        {...panelProps({
          device: requeryDevice,
          taskForm: makeTaskForm(requeryDevice),
        })}
      />,
    );
    expect(screen.getByRole('button', { name: '开始导航' })).toBeDisabled();
    expect(screen.getByText('设备状态待确认，不能开始选点')).toBeInTheDocument();

    const staleCatalogDevice = deviceRecord({ needsCatalogRefresh: true });
    rerender(
      <DetailsPanel
        {...panelProps({
          device: staleCatalogDevice,
          taskForm: makeTaskForm(staleCatalogDevice),
        })}
      />,
    );
    expect(screen.getByRole('button', { name: '开始导航' })).toBeDisabled();
    expect(screen.getByText('设备目录待确认，不能开始选点')).toBeInTheDocument();
  });
});
