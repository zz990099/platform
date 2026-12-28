import { Alert, Empty, Input, Tag, Typography } from 'antd';
import { useState } from 'react';

import type { ConnectionStatus } from '../api/socket';
import type { FrameGraph } from '../geometry/frameGraph';
import { projectDevice } from '../geometry/scene';
import type { DeviceRecord } from '../state/deviceMerge';
import { deviceFrameLabel, deviceStateLabel, resourceLabel } from './labels';

export interface DeviceListProps {
  devices: DeviceRecord[];
  frameGraph: FrameGraph | null;
  currentFrame: string | null;
  connectionStatus: ConnectionStatus;
  error: boolean;
  selectedDeviceId: string | null;
  onSelect: (deviceId: string) => void;
}

export function DeviceList({
  devices,
  frameGraph,
  currentFrame,
  connectionStatus,
  error,
  selectedDeviceId,
  onSelect,
}: DeviceListProps) {
  const [query, setQuery] = useState('');
  const normalizedQuery = query.trim().toLocaleLowerCase();
  const visibleDevices = devices.filter((device) => {
    if (normalizedQuery.length === 0) {
      return true;
    }
    const name = device.description?.name ?? device.device_id;
    return (
      device.device_id.toLocaleLowerCase().includes(normalizedQuery) ||
      name.toLocaleLowerCase().includes(normalizedQuery)
    );
  });

  return (
    <section className="device-list" aria-label="设备列表">
      <div className="pane-heading">
        <Typography.Title level={5}>设备</Typography.Title>
        <Typography.Text type="secondary">{devices.length} 台</Typography.Text>
      </div>
      <Input
        allowClear
        aria-label="搜索设备"
        placeholder="搜索设备名或 ID"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
      />
      {error ? <Alert type="warning" showIcon message="设备目录更新失败" /> : null}
      {connectionStatus === 'unsynced' ? (
        <Alert type="warning" showIcon message="未同步：仅显示已有快照" />
      ) : null}
      {devices.length === 0 && error ? (
        <Alert type="error" showIcon message="设备目录不可用" />
      ) : devices.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无设备" />
      ) : visibleDevices.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的设备" />
      ) : (
        <div className="device-items">
          {visibleDevices.map((device) => {
            const description = device.description;
            const selected = device.device_id === selectedDeviceId;
            const projection = projectDevice(device, frameGraph, currentFrame);
            return (
              <button
                key={device.device_id}
                type="button"
                className={`device-card${selected ? ' device-card-selected' : ''}`}
                aria-pressed={selected}
                onClick={() => onSelect(device.device_id)}
              >
                <div className="device-card-head">
                  <strong>{description?.name ?? device.device_id}</strong>
                  <Tag color={device.state?.connected ? 'success' : 'default'}>
                    {deviceStateLabel(device)}
                  </Tag>
                </div>
                <div className="device-meta">
                  <span>{device.device_id}</span>
                  <span>{description?.device_type ?? '目录待确认'}</span>
                  <span>{deviceFrameLabel(device)}</span>
                </div>
                <div className="device-tags">
                  <Tag color={projection.visible ? 'blue' : 'default'}>
                    {frameGraph === null || currentFrame === null
                      ? '视图待加载'
                      : projection.visible
                        ? '当前系可见'
                        : '当前系不可见'}
                  </Tag>
                  <Tag color={device.resource.status === 'OCCUPIED' ? 'warning' : 'default'}>
                    {resourceLabel(device.resource.status)}
                  </Tag>
                  {device.stateStale ? <Tag color="warning">状态过期</Tag> : null}
                  {device.stateError !== null ? <Tag color="error">状态错误</Tag> : null}
                  {device.frameConflict ? <Tag color="error">定位冲突</Tag> : null}
                  {device.needsCatalogRefresh ? <Tag color="warning">目录待确认</Tag> : null}
                </div>
                {projection.visible && projection.displayedPosition !== null ? (
                  <div className="device-display-position">
                    {currentFrame} ({projection.displayedPosition.x.toFixed(2)},{' '}
                    {projection.displayedPosition.y.toFixed(2)},{' '}
                    {projection.displayedPosition.z.toFixed(2)}) m
                    {projection.yawDeg === null ? '' : ` · ${projection.yawDeg.toFixed(1)}°`}
                  </div>
                ) : null}
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}
