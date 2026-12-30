import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { ApiError, type GatewayApi } from '../api/client';
import {
  GatewayEventConnection,
  resolveGatewayEventsUrl,
  type ConnectionStatus,
  type GatewayWebSocketFactory,
} from '../api/socket';
import type {
  ErrorDetail,
  FramesResponse,
  SubmitTaskRequest,
  TaskInfo,
  TaskSummary,
  TaskTypesResponse,
} from '../api/types';
import {
  applyDeviceDetailResponse,
  applyDeviceListResponse,
  applyDeviceStateEvent,
  beginDeviceGeneration,
  createDeviceCache,
  deviceNeedsCatalogRefresh,
  deviceNeedsStateRequery,
  deviceRequestToken,
  markDeviceCatalogFailed,
  markDeviceUnavailable,
  orderedDeviceRecords,
  type DeviceCache,
  type DeviceRecord,
} from '../state/deviceMerge';
import { useWorkbenchStore } from '../state/store';
import {
  applyTaskDetail,
  applyTaskList,
  applyTaskStateEvent,
  beginTaskGeneration,
  compareRevisions,
  createTaskCache,
  hasActiveTask,
  isTerminalTaskStatus,
  removeTaskRecord,
  selectTaskRecords,
  taskRequestToken,
  type TaskCache,
  type TaskRecord,
} from '../state/taskMerge';

export const DEFAULT_DEVICE_REFRESH_MS = 3_000;
export const DEFAULT_TASK_REFRESH_MS = 5_000;

export const gatewayQueryKeys = {
  frames: ['gateway', 'frames'] as const,
  devices: ['gateway', 'devices'] as const,
  taskTypes: ['gateway', 'task-types'] as const,
  tasks: ['gateway', 'tasks'] as const,
};

export interface UseGatewayWorkbenchOptions {
  api: GatewayApi;
  webSocketFactory: GatewayWebSocketFactory;
  eventUrl?: string;
  deviceRefreshMs?: number;
  taskRefreshMs?: number;
  reconnectBaseMs?: number;
  reconnectMaxMs?: number;
}

export interface GatewayWorkbenchModel {
  connectionStatus: ConnectionStatus;
  frames: FramesResponse | undefined;
  taskTypes: TaskTypesResponse | undefined;
  devices: DeviceRecord[];
  tasks: TaskRecord[];
  selectedDeviceId: string | null;
  selectedTaskId: string | null;
  unavailableTaskId: string | null;
  selectedDevice: DeviceRecord | undefined;
  selectedTask: TaskRecord | undefined;
  framesError: boolean;
  devicesError: boolean;
  taskTypesError: boolean;
  tasksError: boolean;
  taskDetailError: string | null;
  refresh: () => void;
  selectDevice: (deviceId: string | null) => void;
  selectTask: (taskId: string | null) => void;
  getTaskByRequestId: (requestId: string) => Promise<TaskInfo>;
  submitTask: (request: SubmitTaskRequest) => Promise<TaskInfo>;
  cancelTask: (taskId: string) => Promise<TaskInfo>;
  refreshTaskResult: (taskId: string) => Promise<TaskInfo>;
}

interface RefreshActions {
  frames: () => Promise<void>;
  devices: () => Promise<void>;
  taskTypes: () => Promise<void>;
  tasks: () => Promise<void>;
  deviceDetail: (deviceId: string) => Promise<void>;
  taskDetail: (taskId: string, options?: TaskDetailOptions) => Promise<void>;
  all: () => void;
}

interface TaskDetailOptions {
  force?: boolean;
  revision?: string;
}

function mergePendingTaskDetail(
  current: TaskDetailOptions,
  incoming: TaskDetailOptions,
): TaskDetailOptions {
  if (current.force === true || incoming.force === true) {
    return { force: true };
  }
  const currentRevision = current.revision;
  const incomingRevision = incoming.revision;
  if (currentRevision === undefined) {
    return incoming;
  }
  if (incomingRevision === undefined) {
    return current;
  }
  return compareRevisions(incomingRevision, currentRevision) > 0 ? incoming : current;
}

function errorDetail(error: unknown): ErrorDetail {
  if (error instanceof ApiError) {
    return {
      code: error.code,
      message: error.message,
      ...(error.field === undefined ? {} : { field: error.field }),
    };
  }
  return { code: 'REQUEST_FAILED', message: '设备详情读取失败' };
}

function isAborted(error: unknown): boolean {
  return error instanceof ApiError && error.code === 'ABORTED';
}

function recordTrajectories(queryClient: QueryClient): void {
  const cache = queryClient.getQueryData<DeviceCache>(gatewayQueryKeys.devices);
  if (cache === undefined) {
    return;
  }
  const recorder = useWorkbenchStore.getState().recordTrajectory;
  for (const record of Object.values(cache.records)) {
    recorder(record.device_id, record.state);
  }
}

export function useGatewayWorkbench(options: UseGatewayWorkbenchOptions): GatewayWorkbenchModel {
  const {
    api,
    webSocketFactory,
    eventUrl,
    deviceRefreshMs = DEFAULT_DEVICE_REFRESH_MS,
    taskRefreshMs = DEFAULT_TASK_REFRESH_MS,
    reconnectBaseMs,
    reconnectMaxMs,
  } = options;
  const queryClient = useQueryClient();
  const connectionUrl = useMemo(() => resolveGatewayEventsUrl(eventUrl), [eventUrl]);

  const connectionStatus = useWorkbenchStore((state) => state.connectionStatus);
  const selectedDeviceId = useWorkbenchStore((state) => state.selectedDeviceId);
  const selectedTaskId = useWorkbenchStore((state) => state.selectedTaskId);
  const unavailableTaskId = useWorkbenchStore((state) => state.unavailableTaskId);
  const setConnectionStatus = useWorkbenchStore((state) => state.setConnectionStatus);
  const selectDevice = useWorkbenchStore((state) => state.selectDevice);
  const selectTask = useWorkbenchStore((state) => state.selectTask);
  const markTaskUnavailable = useWorkbenchStore((state) => state.markTaskUnavailable);

  const generationRef = useRef(0);
  const devicesFetchingRef = useRef(false);
  const tasksFetchingRef = useRef(false);
  const deviceDetailsInFlightRef = useRef(new Set<string>());
  const taskDetailsInFlightRef = useRef(new Set<string>());
  const pendingTaskDetailsRef = useRef(new Map<string, TaskDetailOptions>());
  const requestedDetailRevisionRef = useRef(new Map<string, string>());
  const manualControllersRef = useRef(new Set<AbortController>());
  const refreshActionsRef = useRef<RefreshActions | null>(null);
  const mountedRef = useRef(true);
  const [taskDetailError, setTaskDetailError] = useState<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const ensureGeneration = useCallback(
    (generation: number) => {
      if (generation <= generationRef.current) {
        return;
      }
      generationRef.current = generation;
      for (const controller of manualControllersRef.current) {
        controller.abort();
      }
      manualControllersRef.current.clear();
      deviceDetailsInFlightRef.current.clear();
      taskDetailsInFlightRef.current.clear();
      pendingTaskDetailsRef.current.clear();
      queryClient.setQueryData<DeviceCache>(gatewayQueryKeys.devices, (current) =>
        beginDeviceGeneration(current ?? createDeviceCache(generation), generation),
      );
      queryClient.setQueryData<TaskCache>(gatewayQueryKeys.tasks, (current) =>
        beginTaskGeneration(current ?? createTaskCache(generation), generation),
      );
    },
    [queryClient],
  );

  const framesQuery = useQuery<FramesResponse>({
    queryKey: gatewayQueryKeys.frames,
    queryFn: ({ signal }) => api.getFrames(signal),
    enabled: false,
    retry: false,
    staleTime: Infinity,
    gcTime: Infinity,
  });

  const devicesQuery = useQuery<DeviceCache>({
    queryKey: gatewayQueryKeys.devices,
    queryFn: async ({ signal }) => {
      const generation = generationRef.current;
      const current =
        queryClient.getQueryData<DeviceCache>(gatewayQueryKeys.devices) ??
        createDeviceCache(generation);
      const token = deviceRequestToken(current);
      try {
        const response = await api.listDevices(signal);
        const latest = queryClient.getQueryData<DeviceCache>(gatewayQueryKeys.devices) ?? current;
        return applyDeviceListResponse(latest, response.devices, token);
      } catch (error) {
        if (!isAborted(error)) {
          const latest = queryClient.getQueryData<DeviceCache>(gatewayQueryKeys.devices) ?? current;
          queryClient.setQueryData(
            gatewayQueryKeys.devices,
            markDeviceCatalogFailed(latest, token),
          );
        }
        throw error;
      }
    },
    enabled: false,
    retry: false,
    staleTime: Infinity,
    gcTime: Infinity,
  });

  const taskTypesQuery = useQuery<TaskTypesResponse>({
    queryKey: gatewayQueryKeys.taskTypes,
    queryFn: ({ signal }) => api.getTaskTypes(signal),
    enabled: false,
    retry: false,
    staleTime: Infinity,
    gcTime: Infinity,
  });

  const tasksQuery = useQuery<TaskCache>({
    queryKey: gatewayQueryKeys.tasks,
    queryFn: async ({ signal }) => {
      const generation = generationRef.current;
      const current =
        queryClient.getQueryData<TaskCache>(gatewayQueryKeys.tasks) ?? createTaskCache(generation);
      const token = taskRequestToken(current);
      const response = await api.listTasks({}, signal);
      const latest = queryClient.getQueryData<TaskCache>(gatewayQueryKeys.tasks) ?? current;
      return applyTaskList(latest, response.tasks, token, { complete: true });
    },
    enabled: false,
    retry: false,
    staleTime: Infinity,
    gcTime: Infinity,
  });

  const fetchDeviceDetail = useCallback(
    async (deviceId: string): Promise<void> => {
      if (deviceDetailsInFlightRef.current.has(deviceId)) {
        return;
      }
      deviceDetailsInFlightRef.current.add(deviceId);
      const controller = new AbortController();
      manualControllersRef.current.add(controller);
      const current =
        queryClient.getQueryData<DeviceCache>(gatewayQueryKeys.devices) ??
        createDeviceCache(generationRef.current);
      try {
        const token = deviceRequestToken(current);
        const response = await api.getDevice(deviceId, controller.signal);
        const latest = queryClient.getQueryData<DeviceCache>(gatewayQueryKeys.devices) ?? current;
        queryClient.setQueryData(
          gatewayQueryKeys.devices,
          applyDeviceDetailResponse(latest, response, token),
        );
        recordTrajectories(queryClient);
      } catch (error) {
        if (!isAborted(error)) {
          const latest = queryClient.getQueryData<DeviceCache>(gatewayQueryKeys.devices) ?? current;
          queryClient.setQueryData(
            gatewayQueryKeys.devices,
            markDeviceUnavailable(latest, deviceId, errorDetail(error)),
          );
        }
      } finally {
        deviceDetailsInFlightRef.current.delete(deviceId);
        manualControllersRef.current.delete(controller);
      }
    },
    [api, queryClient],
  );

  const fetchTaskDetail = useCallback(
    async (taskId: string, detailOptions: TaskDetailOptions = {}): Promise<void> => {
      if (taskDetailsInFlightRef.current.has(taskId)) {
        const pending = pendingTaskDetailsRef.current.get(taskId);
        pendingTaskDetailsRef.current.set(
          taskId,
          pending === undefined ? detailOptions : mergePendingTaskDetail(pending, detailOptions),
        );
        return;
      }
      const requestedRevision = detailOptions.revision;
      if (
        !detailOptions.force &&
        requestedRevision !== undefined &&
        requestedDetailRevisionRef.current.get(taskId) === requestedRevision
      ) {
        return;
      }

      taskDetailsInFlightRef.current.add(taskId);
      const controller = new AbortController();
      manualControllersRef.current.add(controller);
      try {
        const current =
          queryClient.getQueryData<TaskCache>(gatewayQueryKeys.tasks) ??
          createTaskCache(generationRef.current);
        const token = taskRequestToken(current);
        const info = await api.getTask(taskId, controller.signal);
        const latest = queryClient.getQueryData<TaskCache>(gatewayQueryKeys.tasks) ?? current;
        queryClient.setQueryData(gatewayQueryKeys.tasks, applyTaskDetail(latest, info, token));
        requestedDetailRevisionRef.current.set(taskId, info.summary.revision);
        setTaskDetailError(null);
      } catch (error) {
        if (isAborted(error)) {
          return;
        }
        if (error instanceof ApiError && error.status === 404) {
          queryClient.setQueryData<TaskCache>(gatewayQueryKeys.tasks, (current) =>
            current === undefined ? current : removeTaskRecord(current, taskId),
          );
          markTaskUnavailable(taskId);
          setTaskDetailError('任务记录已过期或不可用');
          return;
        }
        setTaskDetailError(error instanceof ApiError ? error.message : '任务详情读取失败');
      } finally {
        taskDetailsInFlightRef.current.delete(taskId);
        manualControllersRef.current.delete(controller);
        const pending = pendingTaskDetailsRef.current.get(taskId);
        if (pending !== undefined) {
          pendingTaskDetailsRef.current.delete(taskId);
          if (mountedRef.current) {
            void refreshActionsRef.current?.taskDetail(taskId, pending);
          }
        }
      }
    },
    [api, markTaskUnavailable, queryClient],
  );

  const applyTaskInfo = useCallback(
    (info: TaskInfo) => {
      if (!mountedRef.current) {
        return;
      }
      const current =
        queryClient.getQueryData<TaskCache>(gatewayQueryKeys.tasks) ??
        createTaskCache(generationRef.current);
      queryClient.setQueryData(
        gatewayQueryKeys.tasks,
        applyTaskDetail(current, info, taskRequestToken(current)),
      );
    },
    [queryClient],
  );

  const getTaskByRequestId = useCallback(
    async (requestId: string): Promise<TaskInfo> => {
      const info = await api.getTaskByRequestId(requestId);
      applyTaskInfo(info);
      return info;
    },
    [api, applyTaskInfo],
  );

  const submitTask = useCallback(
    async (request: SubmitTaskRequest): Promise<TaskInfo> => {
      const info = await api.submitTask(request);
      applyTaskInfo(info);
      return info;
    },
    [api, applyTaskInfo],
  );

  const cancelTask = useCallback(
    async (taskId: string): Promise<TaskInfo> => {
      const info = await api.cancelTask(taskId);
      applyTaskInfo(info);
      return info;
    },
    [api, applyTaskInfo],
  );

  const refreshTaskResult = useCallback(
    async (taskId: string): Promise<TaskInfo> => {
      const info = await api.refreshTaskResult(taskId);
      applyTaskInfo(info);
      return info;
    },
    [api, applyTaskInfo],
  );

  const refreshFrames = useCallback(async (): Promise<void> => {
    try {
      await framesQuery.refetch({ cancelRefetch: false });
    } catch {
      // Query error state is rendered by the top bar.
    }
  }, [framesQuery]);

  const refreshTaskTypes = useCallback(async (): Promise<void> => {
    try {
      await taskTypesQuery.refetch({ cancelRefetch: false });
    } catch {
      // Query error state disables task availability hints.
    }
  }, [taskTypesQuery]);

  const refreshDevices = useCallback(async (): Promise<void> => {
    if (devicesFetchingRef.current) {
      return;
    }
    devicesFetchingRef.current = true;
    try {
      await devicesQuery.refetch({ cancelRefetch: false });
    } catch {
      // The device cache is kept and marked stale by the query function.
    } finally {
      devicesFetchingRef.current = false;
    }
    recordTrajectories(queryClient);
    const latest = queryClient.getQueryData<DeviceCache>(gatewayQueryKeys.devices);
    if (latest !== undefined) {
      for (const deviceId of deviceNeedsStateRequery(latest)) {
        void fetchDeviceDetail(deviceId);
      }
    }
  }, [devicesQuery, fetchDeviceDetail, queryClient]);

  const refreshTasks = useCallback(async (): Promise<void> => {
    if (tasksFetchingRef.current) {
      return;
    }
    tasksFetchingRef.current = true;
    try {
      await tasksQuery.refetch({ cancelRefetch: false });
    } catch {
      // Existing task cache remains available with the query error indicator.
    } finally {
      tasksFetchingRef.current = false;
    }
  }, [tasksQuery]);

  const refreshReadOnly = useCallback(() => {
    const actions = refreshActionsRef.current;
    if (actions === null) {
      return;
    }
    void actions.frames();
    void actions.devices();
    void actions.taskTypes();
    void actions.tasks();
    const interaction = useWorkbenchStore.getState();
    if (interaction.selectedDeviceId !== null) {
      void actions.deviceDetail(interaction.selectedDeviceId);
    }
    if (interaction.selectedTaskId !== null) {
      void actions.taskDetail(interaction.selectedTaskId, { force: true });
    }
  }, []);

  refreshActionsRef.current = {
    frames: refreshFrames,
    devices: refreshDevices,
    taskTypes: refreshTaskTypes,
    tasks: refreshTasks,
    deviceDetail: fetchDeviceDetail,
    taskDetail: fetchTaskDetail,
    all: refreshReadOnly,
  };

  useEffect(() => {
    let disposed = false;
    const connection = new GatewayEventConnection({
      url: connectionUrl,
      factory: webSocketFactory,
      ...(reconnectBaseMs === undefined ? {} : { reconnectBaseMs }),
      ...(reconnectMaxMs === undefined ? {} : { reconnectMaxMs }),
      handlers: {
        onStatus(status) {
          if (!disposed) {
            setConnectionStatus(status);
          }
        },
        onAttempt(generation) {
          if (!disposed) {
            ensureGeneration(generation);
          }
        },
        onReady(generation) {
          if (disposed) {
            return;
          }
          ensureGeneration(generation);
          setConnectionStatus('synced');
          refreshActionsRef.current?.all();
        },
        onEvent(generation, event) {
          if (disposed || generation < generationRef.current) {
            return;
          }
          ensureGeneration(generation);
          if (event.type === 'device.state') {
            const current =
              queryClient.getQueryData<DeviceCache>(gatewayQueryKeys.devices) ??
              createDeviceCache(generation);
            const next = applyDeviceStateEvent(current, event.data, generation);
            queryClient.setQueryData(gatewayQueryKeys.devices, next);
            useWorkbenchStore.getState().recordTrajectory(event.data.device_id, event.data);
            if (deviceNeedsCatalogRefresh(next).includes(event.data.device_id)) {
              void refreshActionsRef.current?.devices();
            }
            return;
          }

          const current =
            queryClient.getQueryData<TaskCache>(gatewayQueryKeys.tasks) ??
            createTaskCache(generation);
          const previousStatus: TaskSummary['status'] | undefined =
            current.records[event.data.task_id]?.summary.status;
          const next = applyTaskStateEvent(current, event.data);
          queryClient.setQueryData(gatewayQueryKeys.tasks, next);
          if (
            isTerminalTaskStatus(event.data.status) &&
            (previousStatus === undefined || !isTerminalTaskStatus(previousStatus))
          ) {
            void refreshActionsRef.current?.devices();
          }
          if (useWorkbenchStore.getState().selectedTaskId === event.data.task_id) {
            void refreshActionsRef.current?.taskDetail(event.data.task_id, {
              revision: event.data.revision,
            });
          }
        },
        onProtocolError() {
          // Valid Gateway frames are strictly validated; malformed frames are ignored.
        },
      },
    });
    connection.start();

    return () => {
      disposed = true;
      connection.stop();
      for (const controller of manualControllersRef.current) {
        controller.abort();
      }
      manualControllersRef.current.clear();
      pendingTaskDetailsRef.current.clear();
      void queryClient.cancelQueries({ queryKey: gatewayQueryKeys.frames });
      void queryClient.cancelQueries({ queryKey: gatewayQueryKeys.devices });
      void queryClient.cancelQueries({ queryKey: gatewayQueryKeys.taskTypes });
      void queryClient.cancelQueries({ queryKey: gatewayQueryKeys.tasks });
    };
  }, [
    connectionUrl,
    ensureGeneration,
    queryClient,
    reconnectBaseMs,
    reconnectMaxMs,
    setConnectionStatus,
    webSocketFactory,
  ]);

  useEffect(() => {
    const deviceTimer = window.setInterval(() => {
      void refreshActionsRef.current?.devices();
    }, deviceRefreshMs);
    const taskTimer = window.setInterval(() => {
      const cache = queryClient.getQueryData<TaskCache>(gatewayQueryKeys.tasks);
      if (cache !== undefined && hasActiveTask(cache)) {
        void refreshActionsRef.current?.tasks();
      }
    }, taskRefreshMs);
    return () => {
      window.clearInterval(deviceTimer);
      window.clearInterval(taskTimer);
    };
  }, [deviceRefreshMs, queryClient, taskRefreshMs]);

  useEffect(() => {
    const handleVisibility = (): void => {
      if (document.visibilityState === 'visible') {
        refreshReadOnly();
      }
    };
    document.addEventListener('visibilitychange', handleVisibility);
    return () => document.removeEventListener('visibilitychange', handleVisibility);
  }, [refreshReadOnly]);

  useEffect(() => {
    if (selectedDeviceId !== null) {
      void refreshActionsRef.current?.deviceDetail(selectedDeviceId);
    }
  }, [selectedDeviceId]);

  useEffect(() => {
    if (selectedTaskId !== null) {
      setTaskDetailError(null);
      void refreshActionsRef.current?.taskDetail(selectedTaskId, { force: true });
    }
  }, [selectedTaskId]);

  const deviceCache = devicesQuery.data ?? createDeviceCache(generationRef.current);
  const taskCache = tasksQuery.data ?? createTaskCache(generationRef.current);
  const devices = orderedDeviceRecords(deviceCache);
  const tasks = selectTaskRecords(taskCache);
  const selectedDevice =
    selectedDeviceId === null ? undefined : deviceCache.records[selectedDeviceId];
  const selectedTask = selectedTaskId === null ? undefined : taskCache.records[selectedTaskId];

  return {
    connectionStatus,
    frames: framesQuery.data,
    taskTypes: taskTypesQuery.data,
    devices,
    tasks,
    selectedDeviceId,
    selectedTaskId,
    unavailableTaskId,
    selectedDevice,
    selectedTask,
    framesError: framesQuery.isError,
    devicesError: devicesQuery.isError,
    taskTypesError: taskTypesQuery.isError,
    tasksError: tasksQuery.isError,
    taskDetailError,
    refresh: refreshReadOnly,
    selectDevice,
    selectTask,
    getTaskByRequestId,
    submitTask,
    cancelTask,
    refreshTaskResult,
  };
}
