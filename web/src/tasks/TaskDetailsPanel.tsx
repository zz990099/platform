import { Alert, Button, Descriptions, Space, Tag, Typography } from 'antd';

import type { FrameGraph } from '../geometry/frameGraph';
import { extractTaskTarget } from '../geometry/scene';
import type { DeviceRecord } from '../state/deviceMerge';
import type { TaskRecord } from '../state/taskMerge';
import { formatJsonObject, taskStatusColor } from '../workbench/labels';
import { findTaskUI } from './registry';

export interface TaskDetailsActions {
  cancelInFlight: boolean;
  refreshInFlight: boolean;
  cancelError: string | null;
  refreshError: string | null;
  onCancelTask: (taskId: string) => void;
  onRefreshTaskResult: (taskId: string) => void;
}

export interface TaskDetailsPanelProps {
  task: TaskRecord;
  frameGraph: FrameGraph | null;
  currentFrame: string | null;
  relatedDevice: DeviceRecord | undefined;
  taskDetailError: string | null;
  actions: TaskDetailsActions;
}

function formatCoordinates(position: { x: number; y: number; z: number }): string {
  return `(${position.x.toFixed(2)}, ${position.y.toFixed(2)}, ${position.z.toFixed(2)}) m`;
}

export function TaskDetailsPanel({
  task,
  frameGraph,
  currentFrame,
  relatedDevice,
  taskDetailError,
  actions,
}: TaskDetailsPanelProps) {
  const status = task.summary.status;
  const target = extractTaskTarget(task);
  const displayedTarget =
    target === null || frameGraph === null || currentFrame === null
      ? undefined
      : frameGraph.transformPosition(target, currentFrame);
  const taskUI = findTaskUI(task.summary.task_type);
  const FeedbackComponent = taskUI?.Feedback;
  const ResultComponent = taskUI?.Result;
  const relatedFrame = relatedDevice?.state?.pose?.position.local?.frame_id ?? '关联设备未知';
  const canCancel = status === 'PENDING' || status === 'RUNNING';
  const canRefresh = status === 'RUNNING' || status === 'CANCELING';
  const resultTimeout =
    task.summary.reason === 'RESULT_TIMEOUT' && (status === 'RUNNING' || status === 'CANCELING');

  let unknownMessage: string | null = null;
  if (status === 'UNKNOWN') {
    if (task.summary.reason === 'SUBMISSION_UNKNOWN') {
      unknownMessage = '提交结果未知：任务可能已执行，页面仅展示原记录';
    } else if (task.summary.reason === 'RESULT_UNAVAILABLE') {
      unknownMessage = '结果不可用：无法确认任务是否已正常结束';
    } else {
      unknownMessage = '任务状态未知，页面仅展示原记录';
    }
  }

  return (
    <section className="details-panel" aria-label="任务详情">
      <div className="pane-heading">
        <Typography.Title level={5}>任务详情</Typography.Title>
        <Tag color={taskStatusColor(status)}>{status}</Tag>
      </div>
      {taskDetailError !== null ? (
        <Alert type="warning" showIcon message={taskDetailError} />
      ) : null}
      {unknownMessage !== null ? <Alert type="warning" showIcon message={unknownMessage} /> : null}
      {status === 'FAILED' ? (
        <Alert
          type="error"
          showIcon
          message={`任务执行失败${task.summary.reason === undefined ? '' : `：${task.summary.reason}`}`}
        />
      ) : null}
      {status === 'CANCELING' ? (
        <Alert type="info" showIcon message="取消已请求，等待设备真实停止确认" />
      ) : null}
      {resultTimeout ? (
        <Alert type="warning" showIcon message="结果等待超时，可显式重新获取结果" />
      ) : null}

      <Descriptions column={1} size="small" bordered>
        <Descriptions.Item label="任务 ID">{task.summary.task_id}</Descriptions.Item>
        <Descriptions.Item label="类型">{task.summary.task_type}</Descriptions.Item>
        <Descriptions.Item label="Revision">{task.summary.revision}</Descriptions.Item>
        <Descriptions.Item label="原因">{task.summary.reason ?? '无'}</Descriptions.Item>
        <Descriptions.Item label="创建时间">{task.summary.created_at ?? '未知'}</Descriptions.Item>
        <Descriptions.Item label="开始时间">{task.summary.started_at ?? '未知'}</Descriptions.Item>
        <Descriptions.Item label="结束时间">{task.summary.finished_at ?? '未知'}</Descriptions.Item>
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
            <Descriptions.Item label="关联设备定位系">{relatedFrame}</Descriptions.Item>
          </>
        )}
      </Descriptions>
      {task.detailStale ? <Tag color="warning">详情版本落后，等待下次核实</Tag> : null}

      {canCancel || canRefresh ? (
        <div className="details-actions">
          <Space wrap>
            {canCancel ? (
              <Button
                danger
                aria-label="取消任务"
                loading={actions.cancelInFlight}
                disabled={actions.cancelInFlight}
                onClick={() => actions.onCancelTask(task.summary.task_id)}
              >
                取消任务
              </Button>
            ) : null}
            {canRefresh ? (
              <Button
                type={resultTimeout ? 'primary' : 'default'}
                aria-label="重新获取结果"
                loading={actions.refreshInFlight}
                disabled={actions.refreshInFlight}
                onClick={() => actions.onRefreshTaskResult(task.summary.task_id)}
              >
                重新获取结果
              </Button>
            ) : null}
          </Space>
        </div>
      ) : (
        <Typography.Text type="secondary">当前状态仅可查看，不提供写操作</Typography.Text>
      )}
      {actions.cancelError !== null ? (
        <Alert type="error" showIcon message={actions.cancelError} />
      ) : null}
      {actions.refreshError !== null ? (
        <Alert type="error" showIcon message={actions.refreshError} />
      ) : null}

      {task.summary.feedback_error !== undefined ? (
        <Alert type="warning" showIcon message={task.summary.feedback_error.message} />
      ) : task.summary.feedback !== undefined ? (
        <>
          <Typography.Text strong>最近反馈</Typography.Text>
          {FeedbackComponent !== undefined ? (
            <FeedbackComponent feedback={task.summary.feedback} />
          ) : (
            <pre className="json-block">{formatJsonObject(task.summary.feedback)}</pre>
          )}
        </>
      ) : null}

      <Typography.Text strong>原始参数</Typography.Text>
      <pre className="json-block">
        {task.paramsError === null ? formatJsonObject(task.params) : task.paramsError.message}
      </pre>
      <Typography.Text strong>结果</Typography.Text>
      {task.resultError !== null ? (
        <pre className="json-block">{task.resultError.message}</pre>
      ) : task.result !== null ? (
        ResultComponent !== undefined ? (
          <ResultComponent result={task.result} />
        ) : (
          <pre className="json-block">{formatJsonObject(task.result)}</pre>
        )
      ) : (
        <pre className="json-block">{formatJsonObject(null)}</pre>
      )}
    </section>
  );
}
