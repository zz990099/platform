import { Alert, Button, Descriptions, Empty, Tag, Typography } from 'antd';

import type { ConnectionStatus } from '../api/socket';
import type { FrameGraph } from '../geometry/frameGraph';
import {
  draftInvalidationMessage,
  extractTaskTarget,
  projectDevice,
  type DraftInvalidationCode,
} from '../geometry/scene';
import { canPickDevice, type DeviceRecord } from '../state/deviceMerge';
import type { TargetDraft } from '../state/store';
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
  frameGraph: FrameGraph | null;
  currentFrame: string | null;
  device: DeviceRecord | undefined;
  task: TaskRecord | undefined;
  unavailableTaskId: string | null;
  taskDetailError: string | null;
  pickingDeviceId: string | null;
  draftTarget: TargetDraft | null;
  draftInvalidation: DraftInvalidationCode | null;
  onStartPicking: (deviceId: string) => void;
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
  unavailableTaskId,
  taskDetailError,
  pickingDeviceId,
  draftTarget,
  draftInvalidation,
  onStartPicking,
}: DetailsPanelProps) {
  if (task !== undefined) {
    const target = extractTaskTarget(task);
    const displayedTarget =
      target === null || frameGraph === null || currentFrame === null
        ? undefined
        : frameGraph.transformPosition(target, currentFrame);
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
          {target === null ? null : (
            <>
              <Descriptions.Item label="目标（原始）">
                {target.frame_id} {formatCoordinates(target)}
              </Descriptions.Item>
              <Descriptions.Item label="目标（当前视图）">
                {frameGraph === null || currentFrame === null
                  ? '等待空间配置'
                  : displayedTarget === undefined
                    ? `在 ${currentFrame} 不可见`
                    : `${currentFrame} ${formatCoordinates(displayedTarget)}`}
              </Descriptions.Item>
            </>
          )}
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
    const projection = projectDevice(device, frameGraph, currentFrame);
    const displayed = projection.displayedPosition;
    const canPick = frameGraph !== null && canPickDevice(device, connectionStatus);
    const pickDisabledReason =
      connectionStatus !== 'synced'
        ? '连接未同步'
        : device.stateError !== null ||
            device.stateStale ||
            device.frameConflict ||
            device.needsStateRequery
          ? '设备状态待确认'
          : device.description === null || device.needsCatalogRefresh
            ? '设备目录待确认'
            : !device.state?.connected
              ? '设备离线'
              : localPosition === null
                ? '缺少有效局部位姿'
                : frameGraph === null
                  ? '空间配置不可用'
                  : null;
    const orientationDescription =
      pose?.orientation_error !== undefined
        ? `朝向无效：${pose.orientation_error.code}`
        : pose?.orientation === undefined
          ? '朝向未知（隐藏箭头）'
          : '有效朝向';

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
        <div className="details-actions">
          <Button
            type="primary"
            disabled={!canPick}
            onClick={() => onStartPicking(device.device_id)}
          >
            {pickingDeviceId === device.device_id ? '重新选点' : '在原始 Frame 选点'}
          </Button>
          {pickingDeviceId === device.device_id ? <Tag color="processing">选点中</Tag> : null}
          {pickDisabledReason !== null ? (
            <Typography.Text type="secondary">{pickDisabledReason}，不能开始选点</Typography.Text>
          ) : null}
        </div>
        {pickingDeviceId === device.device_id ? (
          <Alert
            type="info"
            showIcon
            message={`点击画布在 ${currentFrame ?? '原始 Frame'} 选择目标点（z=0）`}
          />
        ) : null}
        {draftTarget?.deviceId === device.device_id ? (
          <Alert
            type="info"
            showIcon
            message={`预览目标 ${draftTarget.frameId} (${draftTarget.x.toFixed(2)}, ${draftTarget.y.toFixed(2)}, 0.00) m（仅预览，尚未提交）`}
          />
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
