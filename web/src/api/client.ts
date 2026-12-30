import type {
  DevicesResponse,
  ErrorResponse,
  FramesResponse,
  SubmitTaskRequest,
  TaskFilters,
  TaskInfo,
  TaskListResponse,
  TaskTypesResponse,
} from './types';
import {
  PayloadValidationError,
  parseDevice,
  parseDevicesResponse,
  parseErrorResponse,
  parseFramesResponse,
  parseTaskInfo,
  parseTaskListResponse,
  parseTaskTypesResponse,
} from './validation';

export class ApiError extends Error {
  public constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
    public readonly field?: string,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

export interface GatewayApi {
  getFrames(signal?: AbortSignal): Promise<FramesResponse>;
  listDevices(signal?: AbortSignal): Promise<DevicesResponse>;
  getDevice(deviceId: string, signal?: AbortSignal): Promise<DevicesResponse['devices'][number]>;
  getTaskTypes(signal?: AbortSignal): Promise<TaskTypesResponse>;
  listTasks(filters?: TaskFilters, signal?: AbortSignal): Promise<TaskListResponse>;
  getTask(taskId: string, signal?: AbortSignal): Promise<TaskInfo>;
  getTaskByRequestId(requestId: string, signal?: AbortSignal): Promise<TaskInfo>;
  submitTask(request: SubmitTaskRequest, signal?: AbortSignal): Promise<TaskInfo>;
  cancelTask(taskId: string, signal?: AbortSignal): Promise<TaskInfo>;
  refreshTaskResult(taskId: string, signal?: AbortSignal): Promise<TaskInfo>;
}

interface GatewayApiOptions {
  baseUrl?: string;
  fetchImpl?: typeof fetch;
}

function encodeIdentifier(value: string): string {
  return encodeURIComponent(value);
}

function taskQuery(filters: TaskFilters): string {
  const query = new URLSearchParams();
  if (filters.status !== undefined) {
    query.set('status', filters.status);
  }
  if (filters.task_type !== undefined) {
    query.set('task_type', filters.task_type);
  }
  if (filters.limit !== undefined && filters.limit > 0) {
    query.set('limit', String(filters.limit));
  }
  const encoded = query.toString();
  return encoded.length === 0 ? '' : `?${encoded}`;
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException
    ? error.name === 'AbortError'
    : typeof error === 'object' && error !== null && 'name' in error && error.name === 'AbortError';
}

export function createGatewayApi(options: GatewayApiOptions = {}): GatewayApi {
  const baseUrl = (options.baseUrl ?? '').replace(/\/+$/, '');
  const fetchImpl = options.fetchImpl ?? globalThis.fetch.bind(globalThis);

  async function requestJson<T>(
    path: string,
    parser: (value: unknown) => T,
    init: RequestInit = {},
  ): Promise<T> {
    const headers = new Headers(init.headers);
    headers.set('Accept', 'application/json');
    if (init.body !== undefined) {
      headers.set('Content-Type', 'application/json');
    }

    let response: Response;
    try {
      response = await fetchImpl(`${baseUrl}${path}`, { ...init, headers });
    } catch (error) {
      if (isAbortError(error)) {
        throw new ApiError(0, 'ABORTED', 'gateway request aborted');
      }
      throw new ApiError(0, 'NETWORK_ERROR', 'gateway request failed');
    }

    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      throw new ApiError(response.status, 'INVALID_RESPONSE', 'gateway returned invalid JSON');
    }

    if (!response.ok) {
      let errorPayload: ErrorResponse;
      try {
        errorPayload = parseErrorResponse(payload);
      } catch {
        throw new ApiError(
          response.status,
          `HTTP_${response.status}`,
          `gateway request failed with HTTP ${response.status}`,
        );
      }
      throw new ApiError(
        response.status,
        errorPayload.code,
        errorPayload.message,
        errorPayload.field,
      );
    }

    try {
      return parser(payload);
    } catch (error) {
      if (error instanceof PayloadValidationError) {
        throw new ApiError(response.status, 'INVALID_RESPONSE', error.message);
      }
      throw error;
    }
  }

  return {
    getFrames(signal) {
      return requestJson('/api/v1/frames', parseFramesResponse, { signal });
    },
    listDevices(signal) {
      return requestJson('/api/v1/devices', parseDevicesResponse, { signal });
    },
    getDevice(deviceId, signal) {
      return requestJson(`/api/v1/devices/${encodeIdentifier(deviceId)}`, parseDevice, { signal });
    },
    getTaskTypes(signal) {
      return requestJson('/api/v1/task-types', parseTaskTypesResponse, { signal });
    },
    listTasks(filters = {}, signal) {
      return requestJson(`/api/v1/tasks${taskQuery(filters)}`, parseTaskListResponse, { signal });
    },
    getTask(taskId, signal) {
      return requestJson(`/api/v1/tasks/${encodeIdentifier(taskId)}`, parseTaskInfo, { signal });
    },
    getTaskByRequestId(requestId, signal) {
      return requestJson(`/api/v1/tasks/by-request/${encodeIdentifier(requestId)}`, parseTaskInfo, {
        signal,
      });
    },
    submitTask(request, signal) {
      return requestJson('/api/v1/tasks', parseTaskInfo, {
        method: 'POST',
        body: JSON.stringify(request),
        signal,
      });
    },
    cancelTask(taskId, signal) {
      return requestJson(`/api/v1/tasks/${encodeIdentifier(taskId)}/cancel`, parseTaskInfo, {
        method: 'POST',
        signal,
      });
    },
    refreshTaskResult(taskId, signal) {
      return requestJson(
        `/api/v1/tasks/${encodeIdentifier(taskId)}/refresh-result`,
        parseTaskInfo,
        { method: 'POST', signal },
      );
    },
  };
}
