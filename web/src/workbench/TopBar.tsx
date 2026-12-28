import { Button, Space, Tag, Typography } from 'antd';

import type { ConnectionStatus } from '../api/socket';
import { connectionLabel } from './labels';

export interface TopBarProps {
  connectionStatus: ConnectionStatus;
  currentFrame: string;
  framesError: boolean;
  taskTypesError: boolean;
  onRefresh: () => void;
}

export function TopBar({
  connectionStatus,
  currentFrame,
  framesError,
  taskTypesError,
  onRefresh,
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
          <strong data-testid="current-frame">{currentFrame}</strong>
        </span>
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
