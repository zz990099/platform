import { useCallback, useEffect, useMemo } from 'react';

import { createGatewayApi, type GatewayApi } from '../api/client';
import { createBrowserWebSocket, type GatewayWebSocketFactory } from '../api/socket';
import { FrameGraph } from '../geometry/frameGraph';
import { candidateFrames, evaluateTargetBinding, resolveDeviceClick } from '../geometry/scene';
import { MapCanvas } from '../map/MapCanvas';
import { canPickDevice } from '../state/deviceMerge';
import { useWorkbenchStore } from '../state/store';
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

  const currentFrame = useWorkbenchStore((state) => state.currentFrame);
  const setCurrentFrame = useWorkbenchStore((state) => state.setCurrentFrame);
  const focusView = useWorkbenchStore((state) => state.focusView);
  const selectStoreDevice = useWorkbenchStore((state) => state.selectDevice);
  const beginPicking = useWorkbenchStore((state) => state.beginPicking);
  const pickingDeviceId = useWorkbenchStore((state) => state.pickingDeviceId);
  const draftTarget = useWorkbenchStore((state) => state.draftTarget);
  const draftInvalidation = useWorkbenchStore((state) => state.draftInvalidation);
  const clearDraft = useWorkbenchStore((state) => state.clearDraft);
  const invalidateDraft = useWorkbenchStore((state) => state.invalidateDraft);

  const frameGraphResult = useMemo(() => {
    if (model.frames === undefined) {
      return { graph: null, error: null };
    }
    try {
      return { graph: FrameGraph.fromGateway(model.frames), error: null };
    } catch (error) {
      return {
        graph: null,
        error: error instanceof Error ? error.message : 'Frame 配置无效',
      };
    }
  }, [model.frames]);
  const frameGraph = frameGraphResult.graph;
  const framesError = model.framesError || frameGraphResult.error !== null;
  const effectiveFrame =
    frameGraph === null ? currentFrame : (currentFrame ?? model.frames?.default_frame ?? null);

  useEffect(() => {
    if (currentFrame === null && model.frames !== undefined && frameGraph !== null) {
      setCurrentFrame(model.frames.default_frame);
    }
  }, [currentFrame, frameGraph, model.frames, setCurrentFrame]);

  const frameOptions = useMemo(
    () => candidateFrames(frameGraph, model.devices, model.tasks, effectiveFrame),
    [effectiveFrame, frameGraph, model.devices, model.tasks],
  );

  const handleSelectFrame = useCallback(
    (frameId: string) => {
      setCurrentFrame(frameId);
    },
    [setCurrentFrame],
  );

  const handleSelectDevice = useCallback(
    (deviceId: string) => {
      const record = model.devices.find((device) => device.device_id === deviceId);
      selectStoreDevice(deviceId);
      if (record !== undefined) {
        const action = resolveDeviceClick(record, frameGraph, effectiveFrame);
        if (action.kind === 'switch-and-focus') {
          focusView(action.frameId, action.position.x, action.position.y);
        }
      }
    },
    [effectiveFrame, focusView, frameGraph, model.devices, selectStoreDevice],
  );

  const handleStartPicking = useCallback(
    (deviceId: string) => {
      const record = model.devices.find((device) => device.device_id === deviceId);
      if (
        record === undefined ||
        frameGraph === null ||
        !canPickDevice(record, model.connectionStatus)
      ) {
        return;
      }
      const frameId = record.state?.pose?.position.local?.frame_id;
      if (frameId !== undefined) {
        beginPicking(deviceId, frameId);
      }
    },
    [beginPicking, frameGraph, model.connectionStatus, model.devices],
  );

  useEffect(() => {
    const activeDeviceId = draftTarget?.deviceId ?? pickingDeviceId;
    if (activeDeviceId === null) {
      return;
    }
    const frameId = draftTarget?.frameId ?? effectiveFrame;
    if (frameId === null) {
      invalidateDraft('VIEW_CHANGED');
      return;
    }
    const record = model.devices.find((device) => device.device_id === activeDeviceId);
    const result = evaluateTargetBinding({
      deviceId: activeDeviceId,
      frameId,
      selectedDeviceId: model.selectedDeviceId,
      currentFrame: effectiveFrame,
      connectionStatus: model.connectionStatus,
      record,
    });
    if (!result.valid) {
      invalidateDraft(result.reason);
    }
  }, [
    draftTarget,
    effectiveFrame,
    invalidateDraft,
    model.connectionStatus,
    model.devices,
    model.selectedDeviceId,
    pickingDeviceId,
  ]);

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent): void => {
      if (event.key === 'Escape' && (pickingDeviceId !== null || draftTarget !== null)) {
        clearDraft('CANCELLED');
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [clearDraft, draftTarget, pickingDeviceId]);

  return (
    <div className="workbench-shell">
      <TopBar
        connectionStatus={model.connectionStatus}
        currentFrame={effectiveFrame}
        frames={frameOptions}
        framesError={framesError}
        taskTypesError={model.taskTypesError}
        onRefresh={model.refresh}
        onSelectFrame={handleSelectFrame}
      />
      <div className="workbench-main">
        <DeviceList
          devices={model.devices}
          frameGraph={frameGraph}
          currentFrame={effectiveFrame}
          connectionStatus={model.connectionStatus}
          error={model.devicesError}
          selectedDeviceId={model.selectedDeviceId}
          onSelect={handleSelectDevice}
        />
        <MapCanvas
          frameGraph={frameGraph}
          framesError={framesError}
          currentFrame={effectiveFrame}
          devices={model.devices}
          selectedTask={model.selectedTask}
          connectionStatus={model.connectionStatus}
          onSelectDevice={handleSelectDevice}
        />
        <DetailsPanel
          connectionStatus={model.connectionStatus}
          frameGraph={frameGraph}
          currentFrame={effectiveFrame}
          device={model.selectedDevice}
          task={model.selectedTask}
          unavailableTaskId={model.unavailableTaskId}
          taskDetailError={model.taskDetailError}
          pickingDeviceId={pickingDeviceId}
          draftTarget={draftTarget}
          draftInvalidation={draftInvalidation}
          onStartPicking={handleStartPicking}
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
