import { Alert, Descriptions, Empty, Tag, Typography } from 'antd';

import type { ConnectionStatus } from '../api/socket';
import type { FrameGraph } from '../geometry/frameGraph';
import {
  draftInvalidationMessage,
  projectDevice,
  type DraftInvalidationCode,
} from '../geometry/scene';
import type { DeviceRecord } from '../state/deviceMerge';
import type { TaskRecord } from '../state/taskMerge';
import { TaskDetailsPanel, type TaskDetailsActions } from '../tasks/TaskDetailsPanel';
import type { TaskFormProps } from '../tasks/registry';
import { deviceFrameLabel, deviceStateLabel, resourceLabel } from './labels';

export interface DetailsPanelProps {
  connectionStatus: ConnectionStatus;
  frameGraph: FrameGraph | null;
  currentFrame: string | null;
  device: DeviceRecord | undefined;
  task: TaskRecord | undefined;
  relatedDevice?: DeviceRecord | undefined;
  unavailableTaskId: string | null;
  taskDetailError: string | null;
  draftInvalidation: DraftInvalidationCode | null;
  taskForm: TaskFormProps | null;
  taskActions: TaskDetailsActions;
}

function formatCoordinates(position: { x: number; y: number; z: number }): string {
  return `(${position.x.toFixed(2)}, ${position.y.toFixed(2)}, ${position.z.toFixed(2)}) m`;
}

export function DetailsPanel({
  connectionStatus,
  frameGraph,
  currentFrame,
  device,
  task,
  relatedDevice,
  unavailableTaskId,
  taskDetailError,
  draftInvalidation,
  taskForm,
  taskActions,
}: DetailsPanelProps) {
  if (task !== undefined) {
    return (
      <TaskDetailsPanel
        task={task}
        frameGraph={frameGraph}
        currentFrame={currentFrame}
        relatedDevice={relatedDevice}
        taskDetailError={taskDetailError}
        actions={taskActions}
      />
    );
  }

  if (device !== undefined) {
    const pose = device.state?.pose;
    const localPosition = pose?.position.local ?? null;
    const projection = projectDevice(device, frameGraph, currentFrame);
    const displayed = projection.displayedPosition;
    const orientationDescription =
      pose?.orientation_error !== undefined
        ? `朝向无效：${pose.orientation_error.code}`
        : pose?.orientation === undefined
          ? '朝向未知（隐藏箭头）'
          : '有效朝向';
    const TaskForm = taskForm?.availability.entry?.Form;
    const taskUnavailableReason = taskForm === null ? null : taskForm.availability.reason;

    return (
      <section className="details-panel" aria-label="设备详情">
        <div className="pane-heading">
          <Typography.Title level={5}>设备详情</Typography.Title>
          <Tag color={device.state?.connected ? 'success' : 'default'}>
            {deviceStateLabel(device)}
          </Tag>
        </div>
        {connectionStatus === 'unsynced' ? (
          <Alert type="warning" showIcon message="连接未同步：仅可查看已有快照" />
        ) : null}
        {device.stateError !== null ? (
          <Alert type="error" showIcon message={device.stateError.message} />
        ) : null}
        {device.frameConflict ? (
          <Alert type="error" showIcon message="同一观测时间存在不同 Frame，定位已暂停" />
        ) : null}
        {device.stateStale ? <Tag color="warning">状态已过期</Tag> : null}
        {draftInvalidation !== null ? (
          <Alert type="warning" showIcon message={draftInvalidationMessage(draftInvalidation)} />
        ) : null}
        <Descriptions column={1} size="small" bordered>
          <Descriptions.Item label="设备 ID">{device.device_id}</Descriptions.Item>
          <Descriptions.Item label="名称">
            {device.description?.name ?? '目录待确认'}
          </Descriptions.Item>
          <Descriptions.Item label="类型">
            {device.description?.device_type ?? '未知'}
          </Descriptions.Item>
          <Descriptions.Item label="原始 Frame">{deviceFrameLabel(device)}</Descriptions.Item>
          <Descriptions.Item label="观测时间">
            {device.state?.observed_at ?? '未知'}
          </Descriptions.Item>
          <Descriptions.Item label="原始位置">
            {localPosition === null
              ? '无原始局部定位'
              : `${localPosition.frame_id} (${localPosition.x}, ${localPosition.y}, ${localPosition.z}) m`}
          </Descriptions.Item>
          <Descriptions.Item label="原始朝向">{orientationDescription}</Descriptions.Item>
          <Descriptions.Item label="当前视图">
            {frameGraph === null || currentFrame === null
              ? '等待空间配置'
              : projection.visible && displayed !== null
                ? `${currentFrame} ${formatCoordinates(displayed)}`
                : `在 ${currentFrame} 不可见`}
          </Descriptions.Item>
          <Descriptions.Item label="显示朝向">
            {projection.visible
              ? projection.arrowHidden
                ? '隐藏箭头'
                : projection.yawDeg === null
                  ? '未知'
                  : `${projection.yawDeg.toFixed(1)}°`
              : '—'}
          </Descriptions.Item>
          <Descriptions.Item label="单位">位置 m，朝向 deg，高度 z m</Descriptions.Item>
          <Descriptions.Item label="占用">
            {resourceLabel(device.resource.status)}
            {device.resource.owner_task_id === undefined
              ? ''
              : ` · ${device.resource.owner_task_id}`}
          </Descriptions.Item>
          <Descriptions.Item label="支持操作">
            {device.description?.supported_actions.join('、') || '无'}
          </Descriptions.Item>
        </Descriptions>
        {device.resourceError !== null ? (
          <Alert type="warning" showIcon message="占用查询失败，资源状态为 UNKNOWN" />
        ) : null}
        {TaskForm !== undefined && taskForm !== null ? (
          <TaskForm {...taskForm} />
        ) : taskUnavailableReason !== null ? (
          <Alert type="warning" showIcon message={`任务入口不可用：${taskUnavailableReason}`} />
        ) : null}
      </section>
    );
  }

  return (
    <section className="details-panel" aria-label="详情">
      {draftInvalidation !== null ? (
        <Alert type="warning" showIcon message={draftInvalidationMessage(draftInvalidation)} />
      ) : null}
      {unavailableTaskId !== null ? (
        <Alert type="warning" showIcon message={`任务 ${unavailableTaskId} 已不可用或已过期`} />
      ) : null}
      <Empty description="选择设备或任务查看详情" />
    </section>
  );
}
