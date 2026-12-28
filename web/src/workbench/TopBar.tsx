import { Button, Space, Tag, Typography } from 'antd';

import type { ConnectionStatus } from '../api/socket';
import { connectionLabel } from './labels';

export interface TopBarProps {
  connectionStatus: ConnectionStatus;
  currentFrame: string | null;
  frames: readonly string[];
  framesError: boolean;
  taskTypesError: boolean;
  onRefresh: () => void;
  onSelectFrame: (frame: string) => void;
}

export function TopBar({
  connectionStatus,
  currentFrame,
  frames,
  framesError,
  taskTypesError,
  onRefresh,
  onSelectFrame,
}: TopBarProps) {
  const connectionColor =
    connectionStatus === 'synced'
      ? 'success'
      : connectionStatus === 'connecting'
        ? 'processing'
        : 'warning';

  return (
    <header className="top-bar" aria-label="工作台顶栏">
      <div className="brand-block">
        <Typography.Title level={5} className="brand-title">
          指令调度平台
        </Typography.Title>
        <Typography.Text type="secondary">单站 Mock 工作台</Typography.Text>
      </div>
      <Space size="middle" wrap>
        <span>
          当前 Frame：
          <strong data-testid="current-frame">{currentFrame ?? '未加载'}</strong>
        </span>
        <label className="frame-switcher">
          <span>切换视图</span>
          <select
            aria-label="切换视图"
            value={currentFrame ?? ''}
            disabled={frames.length === 0}
            onChange={(event) => {
              if (event.target.value !== '') {
                onSelectFrame(event.target.value);
              }
            }}
          >
            {frames.length === 0 ? <option value="">未加载</option> : null}
            {frames.map((frame) => (
              <option key={frame} value={frame}>
                {frame}
              </option>
            ))}
          </select>
        </label>
        <Tag color={connectionColor} data-testid="connection-status">
          {connectionLabel(connectionStatus)}
        </Tag>
        {framesError ? <Tag color="error">Frame 配置不可用</Tag> : null}
        {taskTypesError ? <Tag color="error">任务类型不可用</Tag> : null}
        <Button onClick={onRefresh} aria-label="刷新快照">
          刷新快照
        </Button>
      </Space>
    </header>
  );
}
