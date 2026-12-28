import { Alert, Button, Input, Space, Tag, Typography } from 'antd';
import { useEffect, useState } from 'react';

import type { JsonObject, JsonValue } from '../api/types';
import {
  deviceNavigationDisabledReason,
  type TaskFeedbackProps,
  type TaskFormProps,
  type TaskResultProps,
} from './registry';

function parseFiniteInput(value: string): number | null {
  if (value.trim() === '') {
    return null;
  }
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function isJsonObject(value: JsonValue | undefined): value is JsonObject {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function formatNumber(value: number): string {
  return value.toFixed(2);
}

export function MoveToTaskForm({
  device,
  availability,
  frameGraph,
  connectionStatus,
  draftTarget,
  speedInput,
  picking,
  submissionInFlight,
  submissionError,
  pendingSubmission,
  onStartPicking,
  onSetDraftPoint,
  onSpeedInputChange,
  onSubmit,
  onVerifyPending,
  onDismissPending,
}: TaskFormProps) {
  const [xText, setXText] = useState('');
  const [yText, setYText] = useState('');

  useEffect(() => {
    if (draftTarget === null) {
      setXText('');
      setYText('');
      return;
    }
    setXText(String(draftTarget.x));
    setYText(String(draftTarget.y));
  }, [draftTarget]);

  const parsedX = parseFiniteInput(xText);
  const parsedY = parseFiniteInput(yText);
  const parsedSpeed = parseFiniteInput(speedInput);
  const navigationReason =
    availability.reason ?? deviceNavigationDisabledReason(device, frameGraph, connectionStatus);
  const canStartPicking =
    navigationReason === null && !submissionInFlight && pendingSubmission === null;

  let submitReason: string | null = null;
  if (navigationReason !== null) {
    submitReason = navigationReason;
  } else if (pendingSubmission !== null) {
    submitReason = '存在未确认的提交，请先人工核实';
  } else if (submissionInFlight) {
    submitReason = '任务提交中';
  } else if (draftTarget === null) {
    submitReason = '请先在画布选择目标点';
  } else if (parsedX === null || parsedY === null) {
    submitReason = '目标坐标必须为有限数';
  } else if (parsedSpeed === null || parsedSpeed <= 0) {
    submitReason = '速度必须为有限正数';
  }

  const applyEditedTarget = (): void => {
    if (draftTarget === null || parsedX === null || parsedY === null) {
      return;
    }
    onSetDraftPoint(parsedX, parsedY);
  };

  const submit = (): void => {
    if (draftTarget === null || parsedX === null || parsedY === null || parsedSpeed === null) {
      return;
    }
    onSubmit({
      deviceId: draftTarget.deviceId,
      frameId: draftTarget.frameId,
      x: parsedX,
      y: parsedY,
      speedMps: parsedSpeed,
    });
  };

  return (
    <section className="task-form" aria-label="导航任务">
      <div className="task-form-heading">
        <Typography.Text strong>导航任务</Typography.Text>
        <Space size="small">
          {picking ? <Tag color="processing">选点中</Tag> : null}
          <Tag color="blue">move_to</Tag>
        </Space>
      </div>
      <Space wrap>
        <Button onClick={onStartPicking} disabled={!canStartPicking}>
          {picking ? '重新选点' : '开始导航'}
        </Button>
      </Space>
      {navigationReason !== null ? (
        <Typography.Text type="secondary">{navigationReason}，不能开始选点</Typography.Text>
      ) : null}
      {picking ? (
        <Alert
          type="info"
          showIcon
          message={`点击画布在 ${draftTarget?.frameId ?? device.state?.pose?.position.local?.frame_id ?? '原始 Frame'} 选择目标点（z=0）`}
        />
      ) : null}

      <div className="task-form-grid">
        <label>
          <span>目标 X (m)</span>
          <Input
            aria-label="目标 X (m)"
            type="number"
            step="any"
            value={xText}
            disabled={draftTarget === null || submissionInFlight}
            onChange={(event) => setXText(event.target.value)}
            onBlur={applyEditedTarget}
          />
        </label>
        <label>
          <span>目标 Y (m)</span>
          <Input
            aria-label="目标 Y (m)"
            type="number"
            step="any"
            value={yText}
            disabled={draftTarget === null || submissionInFlight}
            onChange={(event) => setYText(event.target.value)}
            onBlur={applyEditedTarget}
          />
        </label>
      </div>
      <label className="task-form-speed">
        <span>速度 (m/s)</span>
        <Input
          aria-label="速度 (m/s)"
          type="number"
          step="any"
          value={speedInput}
          disabled={submissionInFlight}
          onChange={(event) => onSpeedInputChange(event.target.value)}
        />
      </label>
      {draftTarget === null ? (
        <Typography.Text type="secondary">尚未选择目标点</Typography.Text>
      ) : (
        <Space direction="vertical" size={0}>
          <Typography.Text type="secondary">
            {`预览目标 ${draftTarget.frameId} (${
              parsedX === null ? '无效' : formatNumber(parsedX)
            }, ${parsedY === null ? '无效' : formatNumber(parsedY)}, 0.00) m（仅预览，尚未提交）`}
          </Typography.Text>
          <Typography.Text type="secondary">
            {parsedSpeed === null || parsedSpeed <= 0 ? '速度无效' : `${parsedSpeed} m/s`}
          </Typography.Text>
        </Space>
      )}

      {pendingSubmission !== null ? (
        <Alert
          type="warning"
          showIcon
          message="任务提交结果未知，请人工核实"
          description={
            <div className="submission-pending">
              {submissionError !== null ? (
                <Typography.Text type="danger">{submissionError}</Typography.Text>
              ) : null}
              <span>request_id：{pendingSubmission.request_id}</span>
              <pre className="json-block">{JSON.stringify(pendingSubmission.params, null, 2)}</pre>
              <Space wrap>
                <Button onClick={onVerifyPending} disabled={submissionInFlight}>
                  确认同次运行并按原请求核实
                </Button>
                <Button onClick={onDismissPending} disabled={submissionInFlight}>
                  关闭未知提示（不重发）
                </Button>
              </Space>
            </div>
          }
        />
      ) : submissionError !== null ? (
        <Alert type="error" showIcon message={submissionError} />
      ) : null}

      <Space wrap>
        <Button
          type="primary"
          aria-label="确认发送"
          disabled={submitReason !== null}
          loading={submissionInFlight}
          onClick={submit}
        >
          确认发送
        </Button>
        {submitReason !== null ? (
          <Typography.Text type="secondary">{submitReason}</Typography.Text>
        ) : null}
      </Space>
    </section>
  );
}

export function MoveToFeedback({ feedback }: TaskFeedbackProps) {
  const remaining = feedback['remaining_distance_m'];
  if (typeof remaining === 'number' && Number.isFinite(remaining)) {
    return <Alert type="info" showIcon message={`剩余距离：${remaining.toFixed(2)} m`} />;
  }
  return <pre className="json-block">{JSON.stringify(feedback, null, 2)}</pre>;
}

export function MoveToResult({ result }: TaskResultProps) {
  const finalPosition = result['final_position'];
  const remaining = result['remaining_distance_m'];
  if (isJsonObject(finalPosition)) {
    const local = finalPosition['local'];
    if (isJsonObject(local)) {
      const frameId = local['frame_id'];
      const x = local['x'];
      const y = local['y'];
      const z = local['z'];
      if (
        typeof frameId === 'string' &&
        typeof x === 'number' &&
        Number.isFinite(x) &&
        typeof y === 'number' &&
        Number.isFinite(y) &&
        typeof z === 'number' &&
        Number.isFinite(z)
      ) {
        return (
          <Alert
            type="success"
            showIcon
            message={`最终位置：${frameId} (${formatNumber(x)}, ${formatNumber(y)}, ${formatNumber(z)}) m`}
            description={
              typeof remaining === 'number' && Number.isFinite(remaining)
                ? `剩余距离：${remaining.toFixed(2)} m`
                : undefined
            }
          />
        );
      }
    }
  }
  return <pre className="json-block">{JSON.stringify(result, null, 2)}</pre>;
}
