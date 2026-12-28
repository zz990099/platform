import { Alert, Descriptions, Empty, Tag, Typography } from 'antd';

import type { ConnectionStatus } from '../api/socket';
import type { DeviceRecord } from '../state/deviceMerge';
import type { TaskRecord } from '../state/taskMerge';
import {
  deviceFrameLabel,
  deviceStateLabel,
  formatJsonObject,
  resourceLabel,
  taskStatusColor,
} from './labels';

export interface DetailsPanelProps {
  connectionStatus: ConnectionStatus;
  device: DeviceRecord | undefined;
  task: TaskRecord | undefined;
  unavailableTaskId: string | null;
  taskDetailError: string | null;
}

export function DetailsPanel({
  connectionStatus,
  device,
  task,
  unavailableTaskId,
  taskDetailError,
}: DetailsPanelProps) {
  if (task !== undefined) {
    return (
      <section className="details-panel" aria-label="任务详情">
        <div className="pane-heading">
          <Typography.Title level={5}>任务详情</Typography.Title>
          <Tag color={taskStatusColor(task.summary.status)}>{task.summary.status}</Tag>
        </div>
        {taskDetailError !== null ? (
          <Alert type="warning" showIcon message={taskDetailError} />
        ) : null}
        <Descriptions column={1} size="small" bordered>
          <Descriptions.Item label="任务 ID">{task.summary.task_id}</Descriptions.Item>
          <Descriptions.Item label="类型">{task.summary.task_type}</Descriptions.Item>
          <Descriptions.Item label="Revision">{task.summary.revision}</Descriptions.Item>
          <Descriptions.Item label="原因">{task.summary.reason ?? '无'}</Descriptions.Item>
          <Descriptions.Item label="创建时间">
            {task.summary.created_at ?? '未知'}
          </Descriptions.Item>
        </Descriptions>
        {task.detailStale ? <Tag color="warning">详情版本落后，等待下次核实</Tag> : null}
        <Typography.Text strong>原始参数</Typography.Text>
        <pre className="json-block">
          {task.paramsError === null ? formatJsonObject(task.params) : task.paramsError.message}
        </pre>
        <Typography.Text strong>结果</Typography.Text>
        <pre className="json-block">
          {task.resultError === null ? formatJsonObject(task.result) : task.resultError.message}
        </pre>
      </section>
    );
  }

  if (device !== undefined) {
    const pose = device.state?.pose;
    const localPosition = pose?.position.local ?? null;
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
        <Descriptions column={1} size="small" bordered>
          <Descriptions.Item label="设备 ID">{device.device_id}</Descriptions.Item>
          <Descriptions.Item label="名称">
            {device.description?.name ?? '目录待确认'}
          </Descriptions.Item>
          <Descriptions.Item label="类型">
            {device.description?.device_type ?? '未知'}
          </Descriptions.Item>
          <Descriptions.Item label="Frame">{deviceFrameLabel(device)}</Descriptions.Item>
          <Descriptions.Item label="观测时间">
            {device.state?.observed_at ?? '未知'}
          </Descriptions.Item>
          <Descriptions.Item label="原始位置">
            {localPosition === null
              ? '无原始局部定位'
              : `${localPosition.frame_id} (${localPosition.x}, ${localPosition.y}, ${localPosition.z}) m`}
          </Descriptions.Item>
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
      </section>
    );
  }

  return (
    <section className="details-panel" aria-label="详情">
      {unavailableTaskId !== null ? (
        <Alert type="warning" showIcon message={`任务 ${unavailableTaskId} 已不可用或已过期`} />
      ) : null}
      <Empty description="选择设备或任务查看详情" />
    </section>
  );
}
