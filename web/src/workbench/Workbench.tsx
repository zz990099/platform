import { useMemo } from 'react';

import { createGatewayApi, type GatewayApi } from '../api/client';
import { createBrowserWebSocket, type GatewayWebSocketFactory } from '../api/socket';
import { CanvasShell } from './CanvasShell';
import { DetailsPanel } from './DetailsPanel';
import { DeviceList } from './DeviceList';
import { TaskBar } from './TaskBar';
import { TopBar } from './TopBar';
import { useGatewayWorkbench } from './useGatewayWorkbench';

export interface WorkbenchProps {
  api?: GatewayApi;
  webSocketFactory?: GatewayWebSocketFactory;
  eventUrl?: string;
  deviceRefreshMs?: number;
  taskRefreshMs?: number;
  reconnectBaseMs?: number;
  reconnectMaxMs?: number;
}

export function Workbench({
  api: injectedApi,
  webSocketFactory = createBrowserWebSocket,
  eventUrl,
  deviceRefreshMs,
  taskRefreshMs,
  reconnectBaseMs,
  reconnectMaxMs,
}: WorkbenchProps) {
  const api = useMemo(() => injectedApi ?? createGatewayApi(), [injectedApi]);
  const model = useGatewayWorkbench({
    api,
    webSocketFactory,
    eventUrl,
    deviceRefreshMs,
    taskRefreshMs,
    reconnectBaseMs,
    reconnectMaxMs,
  });

  const currentFrame = model.frames?.default_frame ?? '未加载';

  return (
    <div className="workbench-shell">
      <TopBar
        connectionStatus={model.connectionStatus}
        currentFrame={currentFrame}
        framesError={model.framesError}
        taskTypesError={model.taskTypesError}
        onRefresh={model.refresh}
      />
      <div className="workbench-main">
        <DeviceList
          devices={model.devices}
          connectionStatus={model.connectionStatus}
          error={model.devicesError}
          selectedDeviceId={model.selectedDeviceId}
          onSelect={model.selectDevice}
        />
        <CanvasShell
          frame={currentFrame}
          connectionStatus={model.connectionStatus}
          framesError={model.framesError}
        />
        <DetailsPanel
          connectionStatus={model.connectionStatus}
          device={model.selectedDevice}
          task={model.selectedTask}
          unavailableTaskId={model.unavailableTaskId}
          taskDetailError={model.taskDetailError}
        />
      </div>
      <TaskBar
        tasks={model.tasks}
        error={model.tasksError}
        selectedTaskId={model.selectedTaskId}
        onSelect={model.selectTask}
      />
    </div>
  );
}
