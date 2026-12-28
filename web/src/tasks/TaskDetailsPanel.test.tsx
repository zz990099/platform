import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { FrameGraph } from '../geometry/frameGraph';
import type { DeviceRecord } from '../state/deviceMerge';
import type { TaskRecord } from '../state/taskMerge';
import { framesFixture, makeDeviceState, makeTaskSummary } from '../test/fixtures';
import { TaskDetailsPanel, type TaskDetailsActions } from './TaskDetailsPanel';

const frameGraph = FrameGraph.fromGateway(framesFixture);

function taskRecord(overrides: Partial<TaskRecord> = {}): TaskRecord {
  return {
    summary: makeTaskSummary({
      task_id: 'task-1',
      status: 'RUNNING',
      revision: '10',
      feedback: { remaining_distance_m: 12.5 },
    }),
    params: {
      device_id: 'UAV-001',
      target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
      speed_mps: 1,
    },
    paramsError: null,
    result: null,
    resultError: null,
    detailRevision: '10',
    detailStale: false,
    ...overrides,
  };
}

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

function actions(overrides: Partial<TaskDetailsActions> = {}): TaskDetailsActions {
  return {
    cancelInFlight: false,
    refreshInFlight: false,
    cancelError: null,
    refreshError: null,
    onCancelTask: vi.fn(),
    onRefreshTaskResult: vi.fn(),
    ...overrides,
  };
}

describe('TaskDetailsPanel', () => {
  it('renders move_to feedback, related frame, and both independent actions while running', () => {
    const taskActions = actions();
    render(
      <TaskDetailsPanel
        task={taskRecord()}
        frameGraph={frameGraph}
        currentFrame="map1"
        relatedDevice={deviceRecord()}
        taskDetailError={null}
        actions={taskActions}
      />,
    );

    expect(screen.getByText('map2 (20.00, 35.00, 0.00) m')).toBeInTheDocument();
    expect(screen.getByText('map1 (65.00, 40.00, 5.00) m')).toBeInTheDocument();
    expect(screen.getByText('map2')).toBeInTheDocument();
    expect(screen.getByText('剩余距离：12.50 m')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '取消任务' }));
    fireEvent.click(screen.getByRole('button', { name: '重新获取结果' }));
    expect(taskActions.onCancelTask).toHaveBeenCalledWith('task-1');
    expect(taskActions.onRefreshTaskResult).toHaveBeenCalledWith('task-1');
  });

  it('highlights result timeout and keeps cancel/refresh in-flight state independent', () => {
    const { rerender } = render(
      <TaskDetailsPanel
        task={taskRecord({
          summary: makeTaskSummary({
            task_id: 'task-1',
            status: 'RUNNING',
            revision: '12',
            reason: 'RESULT_TIMEOUT',
          }),
        })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={deviceRecord()}
        taskDetailError={null}
        actions={actions({
          cancelInFlight: true,
          cancelError: 'cancel failed',
          refreshError: 'refresh failed',
        })}
      />,
    );
    expect(screen.getByText('结果等待超时，可显式重新获取结果')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '取消任务' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '重新获取结果' })).toBeEnabled();
    expect(screen.getByText('cancel failed')).toBeInTheDocument();
    expect(screen.getByText('refresh failed')).toBeInTheDocument();

    rerender(
      <TaskDetailsPanel
        task={taskRecord({ summary: makeTaskSummary({ status: 'RUNNING', revision: '12' }) })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={deviceRecord()}
        taskDetailError={null}
        actions={actions({ refreshInFlight: true })}
      />,
    );
    expect(screen.getByRole('button', { name: '取消任务' })).toBeEnabled();
    expect(screen.getByRole('button', { name: '重新获取结果' })).toBeDisabled();
  });

  it('gates actions by real status and distinguishes unknown causes', () => {
    const { rerender } = render(
      <TaskDetailsPanel
        task={taskRecord({
          summary: makeTaskSummary({ status: 'PENDING', revision: '1', feedback: undefined }),
        })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={undefined}
        taskDetailError={null}
        actions={actions()}
      />,
    );
    expect(screen.getByRole('button', { name: '取消任务' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '重新获取结果' })).not.toBeInTheDocument();

    rerender(
      <TaskDetailsPanel
        task={taskRecord({
          summary: makeTaskSummary({ status: 'CANCELING', revision: '4', feedback: undefined }),
        })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={undefined}
        taskDetailError={null}
        actions={actions()}
      />,
    );
    expect(screen.queryByRole('button', { name: '取消任务' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '重新获取结果' })).toBeInTheDocument();
    expect(screen.getByText('取消已请求，等待设备真实停止确认')).toBeInTheDocument();

    rerender(
      <TaskDetailsPanel
        task={taskRecord({
          summary: makeTaskSummary({
            status: 'UNKNOWN',
            reason: 'SUBMISSION_UNKNOWN',
            feedback: undefined,
          }),
        })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={undefined}
        taskDetailError={null}
        actions={actions()}
      />,
    );
    expect(screen.getByText('提交结果未知：任务可能已执行，页面仅展示原记录')).toBeInTheDocument();
    expect(screen.getByText('当前状态仅可查看，不提供写操作')).toBeInTheDocument();

    rerender(
      <TaskDetailsPanel
        task={taskRecord({
          summary: makeTaskSummary({
            status: 'UNKNOWN',
            reason: 'RESULT_UNAVAILABLE',
            feedback: undefined,
          }),
        })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={undefined}
        taskDetailError={null}
        actions={actions()}
      />,
    );
    expect(screen.getByText('结果不可用：无法确认任务是否已正常结束')).toBeInTheDocument();

    rerender(
      <TaskDetailsPanel
        task={taskRecord({
          summary: makeTaskSummary({
            status: 'FAILED',
            reason: 'UNSUPPORTED_FRAME',
            feedback: undefined,
          }),
        })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={undefined}
        taskDetailError={null}
        actions={actions()}
      />,
    );
    expect(screen.getByText('任务执行失败：UNSUPPORTED_FRAME')).toBeInTheDocument();
  });

  it('renders typed move_to results and generic fallbacks for unknown task/payload types', () => {
    const { rerender } = render(
      <TaskDetailsPanel
        task={taskRecord({
          summary: makeTaskSummary({
            status: 'SUCCEEDED',
            feedback: { remaining_distance_m: 0 },
          }),
          result: {
            final_position: {
              local: { frame_id: 'map2', x: 20, y: 35, z: 0 },
            },
            remaining_distance_m: 0,
          },
        })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={deviceRecord()}
        taskDetailError={null}
        actions={actions()}
      />,
    );
    expect(screen.getByText('最终位置：map2 (20.00, 35.00, 0.00) m')).toBeInTheDocument();

    rerender(
      <TaskDetailsPanel
        task={taskRecord({
          summary: makeTaskSummary({
            task_type: 'future_task',
            status: 'RUNNING',
            feedback: { opaque: 1 },
          }),
          result: { opaque: 2 },
        })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={undefined}
        taskDetailError={null}
        actions={actions()}
      />,
    );
    expect(screen.getByText(/"opaque": 1/)).toBeInTheDocument();
    expect(screen.getByText(/"opaque": 2/)).toBeInTheDocument();

    rerender(
      <TaskDetailsPanel
        task={taskRecord({
          summary: makeTaskSummary({
            feedback: undefined,
            feedback_error: { code: 'PAYLOAD_DECODE_FAILED', message: '反馈不可读' },
          }),
        })}
        frameGraph={frameGraph}
        currentFrame="map2"
        relatedDevice={undefined}
        taskDetailError={null}
        actions={actions()}
      />,
    );
    expect(screen.getByText('反馈不可读')).toBeInTheDocument();
  });
});
