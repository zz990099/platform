import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { FrameGraph } from '../geometry/frameGraph';
import type { DeviceRecord } from '../state/deviceMerge';
import { framesFixture, makeDeviceState, taskTypesFixture } from '../test/fixtures';
import { MoveToFeedback, MoveToResult, MoveToTaskForm } from './MoveToTaskForm';
import { resolveTaskAvailability, type TaskFormProps } from './registry';

const frameGraph = FrameGraph.fromGateway(framesFixture);

function deviceRecord(): DeviceRecord {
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
  };
}

function formProps(overrides: Partial<TaskFormProps> = {}): TaskFormProps {
  const device = overrides.device ?? deviceRecord();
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

describe('MoveToTaskForm', () => {
  it('starts navigation, validates edited coordinates, and submits once with speed', () => {
    const onStartPicking = vi.fn();
    const onSetDraftPoint = vi.fn();
    const onSpeedInputChange = vi.fn();
    const onSubmit = vi.fn();
    const { rerender } = render(
      <MoveToTaskForm
        {...formProps({
          onStartPicking,
          onSetDraftPoint,
          onSpeedInputChange,
          onSubmit,
        })}
      />,
    );

    expect(screen.getByRole('button', { name: '确认发送' })).toBeDisabled();
    expect(screen.getByText('请先在画布选择目标点')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '开始导航' }));
    expect(onStartPicking).toHaveBeenCalledTimes(1);

    const draft = {
      deviceId: 'UAV-001',
      frameId: 'map2',
      x: 20,
      y: 35,
      z: 0 as const,
    };
    rerender(
      <MoveToTaskForm
        {...formProps({
          draftTarget: draft,
          picking: true,
          onSetDraftPoint,
          onSpeedInputChange,
          onSubmit,
        })}
      />,
    );
    expect(screen.getByText('选点中')).toBeInTheDocument();
    expect(
      screen.getByText('预览目标 map2 (20.00, 35.00, 0.00) m（仅预览，尚未提交）'),
    ).toBeInTheDocument();
    expect(screen.getByText('1 m/s')).toBeInTheDocument();

    const xInput = screen.getByLabelText('目标 X (m)');
    fireEvent.change(xInput, { target: { value: '' } });
    fireEvent.blur(xInput);
    expect(onSetDraftPoint).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '确认发送' })).toBeDisabled();
    expect(screen.getByText('目标坐标必须为有限数')).toBeInTheDocument();

    fireEvent.change(xInput, { target: { value: '22' } });
    fireEvent.blur(xInput);
    expect(onSetDraftPoint).toHaveBeenCalledWith(22, 35);

    const speedInput = screen.getByLabelText('速度 (m/s)');
    fireEvent.change(speedInput, { target: { value: '0' } });
    expect(onSpeedInputChange).toHaveBeenCalledWith('0');
    rerender(
      <MoveToTaskForm
        {...formProps({
          draftTarget: draft,
          speedInput: '0',
          picking: true,
          onSubmit,
        })}
      />,
    );
    expect(screen.getByRole('button', { name: '确认发送' })).toBeDisabled();
    expect(screen.getByText('速度必须为有限正数')).toBeInTheDocument();

    rerender(
      <MoveToTaskForm
        {...formProps({
          draftTarget: draft,
          speedInput: 'Infinity',
          picking: true,
          onSubmit,
        })}
      />,
    );
    expect(screen.getByRole('button', { name: '确认发送' })).toBeDisabled();
    expect(screen.getByText('速度必须为有限正数')).toBeInTheDocument();

    rerender(
      <MoveToTaskForm
        {...formProps({
          draftTarget: draft,
          speedInput: '2.5',
          picking: true,
          onSubmit,
        })}
      />,
    );
    const submit = screen.getByRole('button', { name: '确认发送' });
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    expect(onSubmit).toHaveBeenCalledWith({
      deviceId: 'UAV-001',
      frameId: 'map2',
      x: 22,
      y: 35,
      speedMps: 2.5,
    });
  });

  it('explains runtime blocks and exposes explicit unknown-submission recovery', () => {
    const device = deviceRecord();
    const onVerifyPending = vi.fn();
    const onDismissPending = vi.fn();
    const pending = {
      request_id: 'f4a82459-82ec-49ee-80ca-3ccf7fa98e2e',
      task_type: 'move_to',
      params: {
        device_id: 'UAV-001',
        target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
        speed_mps: 1,
      },
    };
    const { rerender } = render(
      <MoveToTaskForm
        {...formProps({
          device,
          connectionStatus: 'unsynced',
          draftTarget: {
            deviceId: 'UAV-001',
            frameId: 'map2',
            x: 20,
            y: 35,
            z: 0,
          },
        })}
      />,
    );
    expect(screen.getByRole('button', { name: '开始导航' })).toBeDisabled();
    expect(screen.getByText('连接未同步，不能开始选点')).toBeInTheDocument();

    rerender(
      <MoveToTaskForm
        {...formProps({
          device,
          draftTarget: {
            deviceId: 'UAV-001',
            frameId: 'map2',
            x: 20,
            y: 35,
            z: 0,
          },
          pendingSubmission: pending,
          submissionError: 'gateway timeout',
          onVerifyPending,
          onDismissPending,
        })}
      />,
    );
    expect(screen.getByText('任务提交结果未知，请人工核实')).toBeInTheDocument();
    expect(screen.getByText(`request_id：${pending.request_id}`)).toBeInTheDocument();
    expect(screen.getByText('gateway timeout')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '确认发送' })).toBeDisabled();
    expect(screen.getByText('存在未确认的提交，请先人工核实')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '确认同次运行并按原请求核实' }));
    fireEvent.click(screen.getByRole('button', { name: '关闭未知提示（不重发）' }));
    expect(onVerifyPending).toHaveBeenCalledTimes(1);
    expect(onDismissPending).toHaveBeenCalledTimes(1);

    rerender(
      <MoveToTaskForm
        {...formProps({
          device,
          draftTarget: {
            deviceId: 'UAV-001',
            frameId: 'map2',
            x: 20,
            y: 35,
            z: 0,
          },
          submissionInFlight: true,
        })}
      />,
    );
    expect(screen.getByText('任务提交中')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '确认发送' })).toBeDisabled();

    rerender(
      <MoveToTaskForm
        {...formProps({
          device,
          draftTarget: {
            deviceId: 'UAV-001',
            frameId: 'map2',
            x: 20,
            y: 35,
            z: 0,
          },
          submissionError: 'task service busy',
        })}
      />,
    );
    expect(screen.getByText('task service busy')).toBeInTheDocument();
  });

  it('renders typed move_to feedback/result and falls back to JSON for unknown payloads', () => {
    const { rerender } = render(<MoveToFeedback feedback={{ remaining_distance_m: 12.5 }} />);
    expect(screen.getByText('剩余距离：12.50 m')).toBeInTheDocument();
    rerender(<MoveToFeedback feedback={{ other: 1 }} />);
    expect(screen.getByText(/"other": 1/)).toBeInTheDocument();

    rerender(
      <MoveToResult
        result={{
          final_position: {
            local: { frame_id: 'map2', x: 20, y: 35, z: 0 },
          },
          remaining_distance_m: 0,
        }}
      />,
    );
    expect(screen.getByText('最终位置：map2 (20.00, 35.00, 0.00) m')).toBeInTheDocument();
    expect(screen.getByText('剩余距离：0.00 m')).toBeInTheDocument();
    rerender(
      <MoveToResult
        result={{
          final_position: {
            local: { frame_id: 'map2', x: 20, y: 35, z: 0 },
          },
        }}
      />,
    );
    expect(screen.getByText('最终位置：map2 (20.00, 35.00, 0.00) m')).toBeInTheDocument();
    expect(screen.queryByText(/剩余距离/)).not.toBeInTheDocument();
    rerender(<MoveToResult result={{ other: 2 }} />);
    expect(screen.getByText(/"other": 2/)).toBeInTheDocument();
  });
});
