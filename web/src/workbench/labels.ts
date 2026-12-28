import type { ConnectionStatus } from '../api/socket';
import type { JsonObject, ResourceStatus, TaskStatus } from '../api/types';
import type { DeviceRecord } from '../state/deviceMerge';
import { isTerminalTaskStatus } from '../state/taskMerge';

export type TaskFilter = 'all' | 'active' | 'terminal' | 'unknown';

export function connectionLabel(status: ConnectionStatus): string {
  if (status === 'synced') {
    return '已同步';
  }
  if (status === 'connecting') {
    return '连接中';
  }
  return '未同步（只读）';
}

export function deviceStateLabel(record: DeviceRecord): string {
  if (record.stateError !== null) {
    return '状态读取失败';
  }
  if (record.stateStale) {
    return '状态过期';
  }
  if (record.state === null) {
    return '状态未知';
  }
  if (record.state.connected) {
    return '在线';
  }
  return '离线';
}

export function deviceFrameLabel(record: DeviceRecord): string {
  const pose = record.state?.pose;
  if (pose === undefined) {
    return '无定位';
  }
  if (pose.position.local !== undefined) {
    return pose.position.local.frame_id;
  }
  return '地理坐标';
}

export function resourceLabel(status: ResourceStatus): string {
  if (status === 'FREE') {
    return '资源空闲';
  }
  if (status === 'OCCUPIED') {
    return '资源占用';
  }
  return '占用未知';
}

export function taskStatusColor(
  status: TaskStatus,
): 'default' | 'processing' | 'success' | 'warning' | 'error' {
  switch (status) {
    case 'PENDING':
      return 'default';
    case 'RUNNING':
      return 'processing';
    case 'CANCELING':
      return 'warning';
    case 'SUCCEEDED':
      return 'success';
    case 'FAILED':
      return 'error';
    case 'CANCELED':
      return 'default';
    case 'UNKNOWN':
      return 'warning';
  }
}

export function taskMatchesFilter(status: TaskStatus, filter: TaskFilter): boolean {
  if (filter === 'all') {
    return true;
  }
  if (filter === 'unknown') {
    return status === 'UNKNOWN';
  }
  if (filter === 'terminal') {
    return isTerminalTaskStatus(status);
  }
  return status === 'PENDING' || status === 'RUNNING' || status === 'CANCELING';
}

export function formatJsonObject(value: JsonObject | null): string {
  if (value === null) {
    return '暂无';
  }
  return JSON.stringify(value, null, 2);
}
