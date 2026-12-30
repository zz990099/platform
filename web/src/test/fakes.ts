import type { GatewayApi } from '../api/client';
import type { GatewayWebSocket, GatewayWebSocketFactory } from '../api/socket';
import type {
  DevicesResponse,
  FramesResponse,
  SubmitTaskRequest,
  TaskFilters,
  TaskInfo,
  TaskListResponse,
  TaskTypesResponse,
} from '../api/types';
import {
  devicesFixture,
  deviceDetailFixture,
  finishedTaskFixture,
  framesFixture,
  taskListFixture,
  taskTypesFixture,
} from './fixtures';

type ApiMethod = keyof GatewayApi;

export interface Deferred<T> {
  promise: Promise<T>;
  resolve(value: T): void;
  reject(reason?: unknown): void;
}

export function createDeferred<T>(): Deferred<T> {
  let resolveValue: ((value: T) => void) | undefined;
  let rejectValue: ((reason?: unknown) => void) | undefined;
  const promise = new Promise<T>((resolve, reject) => {
    resolveValue = resolve;
    rejectValue = reject;
  });
  return {
    promise,
    resolve(value) {
      resolveValue?.(value);
    },
    reject(reason) {
      rejectValue?.(reason);
    },
  };
}

export class FakeGatewayApi implements GatewayApi {
  public frames: FramesResponse = framesFixture;
  public devices: DevicesResponse = devicesFixture;
  public taskTypes: TaskTypesResponse = taskTypesFixture;
  public tasks: TaskListResponse = taskListFixture;
  public taskDetails = new Map<string, TaskInfo>();
  public deviceDetails = new Map<string, DevicesResponse['devices'][number]>();
  public verifiedRequestIds: string[] = [];
  public submittedRequests: SubmitTaskRequest[] = [];
  public cancelledTaskIds: string[] = [];
  public refreshedTaskIds: string[] = [];
  public calls: Record<ApiMethod, number> = {
    getFrames: 0,
    listDevices: 0,
    getDevice: 0,
    getTaskTypes: 0,
    listTasks: 0,
    getTask: 0,
    getTaskByRequestId: 0,
    submitTask: 0,
    cancelTask: 0,
    refreshTaskResult: 0,
  };
  public signals: Partial<Record<ApiMethod, (AbortSignal | undefined)[]>> = {};
  private readonly deferred = new Map<ApiMethod, Deferred<unknown>[]>();

  public deferNext<K extends ApiMethod>(method: K): Deferred<Awaited<ReturnType<GatewayApi[K]>>> {
    const deferred = createDeferred<Awaited<ReturnType<GatewayApi[K]>>>();
    const queue = this.deferred.get(method) ?? [];
    queue.push(deferred as Deferred<unknown>);
    this.deferred.set(method, queue);
    return deferred;
  }

  public resetCalls(): void {
    for (const method of Object.keys(this.calls) as ApiMethod[]) {
      this.calls[method] = 0;
    }
  }

  private recordSignal(method: ApiMethod, signal?: AbortSignal): void {
    const signals = this.signals[method] ?? [];
    signals.push(signal);
    this.signals[method] = signals;
  }

  private consumeDeferred<T>(method: ApiMethod): Promise<T> | undefined {
    const queue = this.deferred.get(method);
    const next = queue?.shift();
    return next?.promise as Promise<T> | undefined;
  }

  public getFrames(signal?: AbortSignal): Promise<FramesResponse> {
    this.calls.getFrames += 1;
    this.recordSignal('getFrames', signal);
    return this.consumeDeferred<FramesResponse>('getFrames') ?? Promise.resolve(this.frames);
  }

  public listDevices(signal?: AbortSignal): Promise<DevicesResponse> {
    this.calls.listDevices += 1;
    this.recordSignal('listDevices', signal);
    return this.consumeDeferred<DevicesResponse>('listDevices') ?? Promise.resolve(this.devices);
  }

  public getDevice(
    deviceId: string,
    signal?: AbortSignal,
  ): Promise<DevicesResponse['devices'][number]> {
    this.calls.getDevice += 1;
    this.recordSignal('getDevice', signal);
    const deferred = this.consumeDeferred<DevicesResponse['devices'][number]>('getDevice');
    if (deferred !== undefined) {
      return deferred;
    }
    const detail =
      this.deviceDetails.get(deviceId) ??
      this.devices.devices.find((device) => device.device_id === deviceId) ??
      deviceDetailFixture(deviceId);
    return Promise.resolve(detail);
  }

  public getTaskTypes(signal?: AbortSignal): Promise<TaskTypesResponse> {
    this.calls.getTaskTypes += 1;
    this.recordSignal('getTaskTypes', signal);
    return (
      this.consumeDeferred<TaskTypesResponse>('getTaskTypes') ?? Promise.resolve(this.taskTypes)
    );
  }

  public listTasks(filters: TaskFilters = {}, signal?: AbortSignal): Promise<TaskListResponse> {
    void filters;
    this.calls.listTasks += 1;
    this.recordSignal('listTasks', signal);
    return this.consumeDeferred<TaskListResponse>('listTasks') ?? Promise.resolve(this.tasks);
  }

  public getTask(taskId: string, signal?: AbortSignal): Promise<TaskInfo> {
    this.calls.getTask += 1;
    this.recordSignal('getTask', signal);
    const deferred = this.consumeDeferred<TaskInfo>('getTask');
    if (deferred !== undefined) {
      return deferred;
    }
    const detail = this.taskDetails.get(taskId) ?? finishedTaskFixture;
    return Promise.resolve({
      ...detail,
      summary: { ...detail.summary, task_id: taskId },
    });
  }

  public getTaskByRequestId(requestId: string): Promise<TaskInfo> {
    this.calls.getTaskByRequestId += 1;
    this.verifiedRequestIds.push(requestId);
    return (
      this.consumeDeferred<TaskInfo>('getTaskByRequestId') ?? Promise.resolve(finishedTaskFixture)
    );
  }

  public submitTask(request: SubmitTaskRequest, signal?: AbortSignal): Promise<TaskInfo> {
    this.calls.submitTask += 1;
    this.recordSignal('submitTask', signal);
    this.submittedRequests.push(request);
    return this.consumeDeferred<TaskInfo>('submitTask') ?? Promise.resolve(finishedTaskFixture);
  }

  public cancelTask(taskId: string, signal?: AbortSignal): Promise<TaskInfo> {
    this.calls.cancelTask += 1;
    this.recordSignal('cancelTask', signal);
    this.cancelledTaskIds.push(taskId);
    return (
      this.consumeDeferred<TaskInfo>('cancelTask') ??
      Promise.resolve({
        ...finishedTaskFixture,
        summary: { ...finishedTaskFixture.summary, task_id: taskId },
      })
    );
  }

  public refreshTaskResult(taskId: string, signal?: AbortSignal): Promise<TaskInfo> {
    this.calls.refreshTaskResult += 1;
    this.recordSignal('refreshTaskResult', signal);
    this.refreshedTaskIds.push(taskId);
    return (
      this.consumeDeferred<TaskInfo>('refreshTaskResult') ??
      Promise.resolve({
        ...finishedTaskFixture,
        summary: { ...finishedTaskFixture.summary, task_id: taskId },
      })
    );
  }
}

export class FakeGatewaySocket implements GatewayWebSocket {
  public readonly url: string;
  public onopen: ((event: Event) => void) | null = null;
  public onmessage: ((event: MessageEvent<unknown>) => void) | null = null;
  public onerror: ((event: Event) => void) | null = null;
  public onclose: ((event: CloseEvent) => void) | null = null;
  public closed = false;
  public closeCalls = 0;

  public constructor(url: string) {
    this.url = url;
  }

  public close(): void {
    this.closed = true;
    this.closeCalls += 1;
  }

  public emitReady(): void {
    this.emitMessage(JSON.stringify({ type: 'ready', data: {} }));
  }

  public emitMessage(data: unknown): void {
    this.onmessage?.(new MessageEvent('message', { data }));
  }

  public emitError(): void {
    this.onerror?.(new Event('error'));
  }

  public emitClose(): void {
    this.onclose?.(new Event('close') as CloseEvent);
  }
}

export class FakeSocketFactory {
  public readonly sockets: FakeGatewaySocket[] = [];

  public readonly create: GatewayWebSocketFactory = (url) => {
    const socket = new FakeGatewaySocket(url);
    this.sockets.push(socket);
    return socket;
  };

  public activeSockets(): FakeGatewaySocket[] {
    return this.sockets.filter((socket) => !socket.closed);
  }
}
