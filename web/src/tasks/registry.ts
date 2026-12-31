import type { ComponentType } from 'react';

import type { ConnectionStatus } from '../api/socket';
import type { JsonObject, SubmitTaskRequest, TaskTypeInfo, TaskTypesResponse } from '../api/types';
import type { FrameGraph } from '../geometry/frameGraph';
import type { DeviceRecord } from '../state/deviceMerge';
import type { TargetDraft } from '../state/store';
import { MoveToFeedback, MoveToResult, MoveToTaskForm } from './MoveToTaskForm';

export const MOVE_TO_PARAMS_TYPE = 'command_platform.builtin_tasks.v1.MoveToParams';
export const MOVE_TO_FEEDBACK_TYPE = 'command_platform.devices.v1.NavigateFeedback';
export const MOVE_TO_RESULT_TYPE = 'command_platform.devices.v1.NavigateResult';

export interface TaskAvailability {
  entry: TaskUIEntry | null;
  info: TaskTypeInfo | null;
  reason: string | null;
}

export interface TaskFormProps {
  device: DeviceRecord;
  availability: TaskAvailability;
  frameGraph: FrameGraph | null;
  connectionStatus: ConnectionStatus;
  draftTarget: TargetDraft | null;
  speedInput: string;
  picking: boolean;
  submissionInFlight: boolean;
  submissionError: string | null;
  pendingSubmission: SubmitTaskRequest | null;
  onStartPicking: () => void;
  onSetDraftPoint: (x: number, y: number) => void;
  onSpeedInputChange: (value: string) => void;
  onSubmit: (values: {
    deviceId: string;
    frameId: string;
    x: number;
    y: number;
    speedMps: number;
  }) => void;
  onVerifyPending: () => void;
  onDismissPending: () => void;
}

export interface TaskFeedbackProps {
  feedback: JsonObject;
}

export interface TaskResultProps {
  result: JsonObject;
}

export interface TaskUIEntry {
  taskType: string;
  requiredActions: readonly string[];
  paramsType: string;
  feedbackType: string;
  resultType: string;
  Form: ComponentType<TaskFormProps>;
  Feedback?: ComponentType<TaskFeedbackProps>;
  Result?: ComponentType<TaskResultProps>;
}

export const TASK_UI_REGISTRY: readonly TaskUIEntry[] = [
  {
    taskType: 'move_to',
    requiredActions: ['navigation/navigate'],
    paramsType: MOVE_TO_PARAMS_TYPE,
    feedbackType: MOVE_TO_FEEDBACK_TYPE,
    resultType: MOVE_TO_RESULT_TYPE,
    Form: MoveToTaskForm,
    Feedback: MoveToFeedback,
    Result: MoveToResult,
  },
];

export function findTaskUI(taskType: string): TaskUIEntry | undefined {
  return TASK_UI_REGISTRY.find((entry) => entry.taskType === taskType);
}

export function resolveTaskAvailability(
  taskType: string,
  taskTypes: TaskTypesResponse | undefined,
  device: DeviceRecord,
): TaskAvailability {
  if (taskTypes === undefined) {
    return { entry: null, info: null, reason: '任务类型尚未加载' };
  }

  const info = taskTypes.types.find((entry) => entry.task_type === taskType) ?? null;
  if (info === null) {
    return { entry: null, info: null, reason: '后端未登记该任务类型' };
  }

  const entry = findTaskUI(taskType) ?? null;
  if (entry === null) {
    return { entry: null, info, reason: '前端没有对应表单' };
  }
  if (
    info.params_type !== entry.paramsType ||
    info.feedback_type !== entry.feedbackType ||
    info.result_type !== entry.resultType
  ) {
    return { entry: null, info, reason: '任务契约不匹配' };
  }

  if (device.description === null) {
    return { entry: null, info, reason: '设备目录待确认' };
  }
  const missingActions = entry.requiredActions.filter(
    (action) => !device.description?.supported_actions.includes(action),
  );
  if (missingActions.length > 0) {
    return {
      entry: null,
      info,
      reason: `设备不支持 ${missingActions.join('、')}`,
    };
  }

  return { entry, info, reason: null };
}

export function deviceNavigationDisabledReason(
  device: DeviceRecord,
  frameGraph: FrameGraph | null,
  connectionStatus: ConnectionStatus,
): string | null {
  if (connectionStatus !== 'synced') {
    return '连接未同步';
  }
  if (
    device.stateError !== null ||
    device.stateStale ||
    device.frameConflict ||
    device.needsStateRequery
  ) {
    return '设备状态待确认';
  }
  if (device.description === null || device.needsCatalogRefresh) {
    return '设备目录待确认';
  }
  if (!device.state?.connected) {
    return '设备离线';
  }
  if (device.state.pose?.position.local === undefined) {
    return '缺少有效局部位姿';
  }
  if (frameGraph === null) {
    return '空间配置不可用';
  }
  return null;
}
