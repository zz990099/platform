import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { createGatewayApi, type GatewayApi } from '../api/client';
import { createBrowserWebSocket, type GatewayWebSocketFactory } from '../api/socket';
import type { SubmitTaskRequest } from '../api/types';
import { FrameGraph } from '../geometry/frameGraph';
import { candidateFrames, evaluateTargetBinding, resolveDeviceClick } from '../geometry/scene';
import { MapCanvas } from '../map/MapCanvas';
import { useWorkbenchStore } from '../state/store';
import {
  deviceNavigationDisabledReason,
  resolveTaskAvailability,
  type TaskFormProps,
} from '../tasks/registry';
import { buildMoveToRequest } from '../tasks/requests';
import type { TaskDetailsActions } from '../tasks/TaskDetailsPanel';
import { classifyTaskWriteFailure } from '../tasks/writeOutcome';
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
  const detailKind = useWorkbenchStore((state) => state.detailKind);
  const pickingDeviceId = useWorkbenchStore((state) => state.pickingDeviceId);
  const draftTarget = useWorkbenchStore((state) => state.draftTarget);
  const draftInvalidation = useWorkbenchStore((state) => state.draftInvalidation);
  const moveToSpeedInput = useWorkbenchStore((state) => state.moveToSpeedInput);
  const submissionInFlight = useWorkbenchStore((state) => state.submissionInFlight);
  const submissionError = useWorkbenchStore((state) => state.submissionError);
  const pendingSubmission = useWorkbenchStore((state) => state.pendingSubmission);
  const clearDraft = useWorkbenchStore((state) => state.clearDraft);
  const invalidateDraft = useWorkbenchStore((state) => state.invalidateDraft);
  const setMoveToSpeedInput = useWorkbenchStore((state) => state.setMoveToSpeedInput);
  const dismissPendingSubmission = useWorkbenchStore((state) => state.dismissPendingSubmission);

  const cancelGuardsRef = useRef(new Set<string>());
  const refreshGuardsRef = useRef(new Set<string>());
  const [cancelInFlightTaskIds, setCancelInFlightTaskIds] = useState<Set<string>>(() => new Set());
  const [refreshInFlightTaskIds, setRefreshInFlightTaskIds] = useState<Set<string>>(
    () => new Set(),
  );
  const [cancelError, setCancelError] = useState<{ taskId: string; message: string } | null>(null);
  const [refreshError, setRefreshError] = useState<{ taskId: string; message: string } | null>(
    null,
  );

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
        resolveTaskAvailability('move_to', model.taskTypes, record).reason !== null ||
        deviceNavigationDisabledReason(record, frameGraph, model.connectionStatus) !== null
      ) {
        return;
      }
      const interaction = useWorkbenchStore.getState();
      if (interaction.submissionInFlight || interaction.pendingSubmission !== null) {
        return;
      }
      const frameId = record.state?.pose?.position.local?.frame_id;
      if (frameId !== undefined) {
        beginPicking(deviceId, frameId);
      }
    },
    [beginPicking, frameGraph, model.connectionStatus, model.devices, model.taskTypes],
  );

  const runSubmission = useCallback(
    async (request: SubmitTaskRequest, mode: 'submit' | 'verify'): Promise<void> => {
      useWorkbenchStore.getState().beginSubmission();
      try {
        const info =
          mode === 'verify'
            ? await model.getTaskByRequestId(request.request_id)
            : await model.submitTask(request);
        const state = useWorkbenchStore.getState();
        state.selectTask(info.summary.task_id);
        const deviceId = request.params['device_id'];
        if (typeof deviceId === 'string' && state.draftTarget?.deviceId === deviceId) {
          state.clearDraft('ACCEPTED');
        }
        state.finishSubmission();
      } catch (error) {
        const state = useWorkbenchStore.getState();
        if (mode === 'verify') {
          state.setPendingSubmission(
            request,
            '无法核实原请求，任务可能已执行。请检查设备状态，核实操作不会重发。',
          );
          return;
        }
        const failure = classifyTaskWriteFailure(error, 'submit');
        if (failure.unknown) {
          state.setPendingSubmission(request, failure.message);
        } else {
          state.setSubmissionError(failure.message);
        }
      }
    },
    [model.getTaskByRequestId, model.submitTask],
  );

  const handleSubmitMoveTo = useCallback(
    (values: { deviceId: string; frameId: string; x: number; y: number; speedMps: number }) => {
      const state = useWorkbenchStore.getState();
      if (state.submissionInFlight || state.pendingSubmission !== null) {
        return;
      }
      const device = model.devices.find((entry) => entry.device_id === values.deviceId);
      if (
        device === undefined ||
        resolveTaskAvailability('move_to', model.taskTypes, device).reason !== null ||
        deviceNavigationDisabledReason(device, frameGraph, model.connectionStatus) !== null ||
        model.selectedDeviceId !== values.deviceId ||
        effectiveFrame !== values.frameId ||
        state.draftTarget === null ||
        state.draftTarget.deviceId !== values.deviceId ||
        state.draftTarget.frameId !== values.frameId ||
        !Number.isFinite(values.x) ||
        !Number.isFinite(values.y) ||
        !Number.isFinite(values.speedMps) ||
        values.speedMps <= 0
      ) {
        return;
      }
      const binding = evaluateTargetBinding({
        deviceId: values.deviceId,
        frameId: values.frameId,
        selectedDeviceId: model.selectedDeviceId,
        currentFrame: effectiveFrame,
        connectionStatus: model.connectionStatus,
        record: device,
      });
      if (!binding.valid) {
        state.invalidateDraft(binding.reason);
        return;
      }
      void runSubmission(buildMoveToRequest(values), 'submit');
    },
    [
      effectiveFrame,
      frameGraph,
      model.connectionStatus,
      model.devices,
      model.selectedDeviceId,
      model.taskTypes,
      runSubmission,
    ],
  );

  const handleVerifyPending = useCallback(() => {
    const state = useWorkbenchStore.getState();
    if (state.pendingSubmission === null || state.submissionInFlight) {
      return;
    }
    void runSubmission(state.pendingSubmission, 'verify');
  }, [runSubmission]);

  const handleCancelTask = useCallback(
    (taskId: string) => {
      if (cancelGuardsRef.current.has(taskId)) {
        return;
      }
      cancelGuardsRef.current.add(taskId);
      setCancelInFlightTaskIds((current) => new Set(current).add(taskId));
      setCancelError(null);
      void (async () => {
        try {
          await model.cancelTask(taskId);
        } catch (error) {
          const failure = classifyTaskWriteFailure(error, 'cancel');
          if (failure.code === 'TASK_NOT_FOUND') {
            useWorkbenchStore.getState().markTaskUnavailable(taskId);
          }
          setCancelError({ taskId, message: failure.message });
        } finally {
          cancelGuardsRef.current.delete(taskId);
          setCancelInFlightTaskIds((current) => {
            const next = new Set(current);
            next.delete(taskId);
            return next;
          });
        }
      })();
    },
    [model.cancelTask],
  );

  const handleRefreshTaskResult = useCallback(
    (taskId: string) => {
      if (refreshGuardsRef.current.has(taskId)) {
        return;
      }
      refreshGuardsRef.current.add(taskId);
      setRefreshInFlightTaskIds((current) => new Set(current).add(taskId));
      setRefreshError(null);
      void (async () => {
        try {
          await model.refreshTaskResult(taskId);
        } catch (error) {
          const failure = classifyTaskWriteFailure(error, 'refresh');
          if (failure.code === 'TASK_NOT_FOUND') {
            useWorkbenchStore.getState().markTaskUnavailable(taskId);
          }
          setRefreshError({ taskId, message: failure.message });
        } finally {
          refreshGuardsRef.current.delete(taskId);
          setRefreshInFlightTaskIds((current) => {
            const next = new Set(current);
            next.delete(taskId);
            return next;
          });
        }
      })();
    },
    [model.refreshTaskResult],
  );

  const handleSetDraftPoint = useCallback((x: number, y: number) => {
    useWorkbenchStore.getState().setDraftPoint(x, y);
  }, []);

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

  const activeDevice = detailKind === 'device' ? model.selectedDevice : undefined;
  const activeTask = detailKind === 'task' ? model.selectedTask : undefined;
  const taskForm: TaskFormProps | null =
    activeDevice === undefined
      ? null
      : {
          device: activeDevice,
          availability: resolveTaskAvailability('move_to', model.taskTypes, activeDevice),
          frameGraph,
          connectionStatus: model.connectionStatus,
          draftTarget: draftTarget?.deviceId === activeDevice.device_id ? draftTarget : null,
          speedInput: moveToSpeedInput,
          picking: pickingDeviceId === activeDevice.device_id,
          submissionInFlight,
          submissionError,
          pendingSubmission,
          onStartPicking: () => handleStartPicking(activeDevice.device_id),
          onSetDraftPoint: handleSetDraftPoint,
          onSpeedInputChange: setMoveToSpeedInput,
          onSubmit: handleSubmitMoveTo,
          onVerifyPending: handleVerifyPending,
          onDismissPending: dismissPendingSubmission,
        };

  const relatedDeviceIdValue = model.selectedTask?.params?.['device_id'];
  const relatedDeviceId =
    typeof relatedDeviceIdValue === 'string' ? relatedDeviceIdValue : model.selectedDeviceId;
  const relatedDevice =
    relatedDeviceId === null
      ? undefined
      : model.devices.find((device) => device.device_id === relatedDeviceId);
  const activeTaskId = activeTask?.summary.task_id ?? null;
  const taskActions: TaskDetailsActions = {
    cancelInFlight: activeTaskId !== null && cancelInFlightTaskIds.has(activeTaskId),
    refreshInFlight: activeTaskId !== null && refreshInFlightTaskIds.has(activeTaskId),
    cancelError:
      activeTaskId !== null && cancelError?.taskId === activeTaskId ? cancelError.message : null,
    refreshError:
      activeTaskId !== null && refreshError?.taskId === activeTaskId ? refreshError.message : null,
    onCancelTask: handleCancelTask,
    onRefreshTaskResult: handleRefreshTaskResult,
  };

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
          device={activeDevice}
          task={activeTask}
          relatedDevice={relatedDevice}
          unavailableTaskId={model.unavailableTaskId}
          taskDetailError={model.taskDetailError}
          draftInvalidation={draftInvalidation}
          taskForm={taskForm}
          taskActions={taskActions}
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
