import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Device } from '../api/types';
import { ApiError } from '../api/client';
import { useWorkbenchStore } from '../state/store';
import { FakeGatewayApi, FakeSocketFactory } from '../test/fakes';
import {
  devicesFixture,
  finishedTaskFixture,
  makeDeviceState,
  runningTaskFixture,
  taskRunningEventFixture,
  taskTerminalEventFixture,
} from '../test/fixtures';
import { useGatewayWorkbench, type GatewayWorkbenchModel } from './useGatewayWorkbench';

function providerWrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  };
}

function setupHook() {
  const api = new FakeGatewayApi();
  const sockets = new FakeSocketFactory();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const rendered = renderHook<GatewayWorkbenchModel, unknown>(
    () =>
      useGatewayWorkbench({
        api,
        webSocketFactory: sockets.create,
        eventUrl: 'ws://gateway.test/api/v1/events',
        reconnectBaseMs: 100,
        reconnectMaxMs: 200,
      }),
    { wrapper: providerWrapper(queryClient) },
  );
  return { api, sockets, queryClient, ...rendered };
}

async function flushMicrotasks(turns = 16): Promise<void> {
  for (let index = 0; index < turns; index += 1) {
    await Promise.resolve();
  }
}

beforeEach(() => {
  useWorkbenchStore.getState().resetInteraction();
});

afterEach(() => {
  vi.useRealTimers();
});

describe('useGatewayWorkbench synchronization', () => {
  it('fetches four snapshots after ready and merges LIVE events that arrive first', async () => {
    const context = setupHook();
    const socket = context.sockets.sockets[0];
    if (socket === undefined) {
      throw new Error('socket missing');
    }
    const deferredDevices = context.api.deferNext('listDevices');
    const deferredDeviceDetail = context.api.deferNext('getDevice');

    await act(async () => {
      socket.emitReady();
      await flushMicrotasks();
    });
    expect(context.result.current.connectionStatus).toBe('synced');
    expect(context.api.calls.getFrames).toBe(1);
    expect(context.api.calls.listDevices).toBe(1);
    expect(context.api.calls.getTaskTypes).toBe(1);
    expect(context.api.calls.listTasks).toBe(1);

    const liveState = makeDeviceState({
      device_id: 'UAV-001',
      connected: false,
      observed_at: '2026-12-26T10:00:05Z',
    });
    await act(async () => {
      socket.emitMessage(
        JSON.stringify({
          type: 'device.state',
          data: liveState,
        }),
      );
      await flushMicrotasks();
    });
    expect(context.result.current.devices[0]).toMatchObject({
      device_id: 'UAV-001',
      description: null,
      needsCatalogRefresh: true,
    });
    expect(context.result.current.devices[0]?.state?.connected).toBe(false);

    await act(async () => {
      deferredDevices.resolve(devicesFixture);
      await flushMicrotasks(8);
    });
    await waitFor(() => expect(context.api.calls.getDevice).toBe(1));
    const postSnapshot = context.result.current.devices.find(
      (device) => device.device_id === 'UAV-001',
    );
    expect(postSnapshot?.state?.connected).toBe(false);
    expect(postSnapshot?.needsStateRequery).toBe(true);

    const baseUav = devicesFixture.devices.find((device) => device.device_id === 'UAV-001');
    if (baseUav === undefined) {
      throw new Error('UAV fixture missing');
    }
    const reconciled: Device = {
      ...baseUav,
      state: makeDeviceState({
        connected: false,
        observed_at: '2026-12-26T10:00:06Z',
      }),
    };
    await act(async () => {
      deferredDeviceDetail.resolve(reconciled);
      await flushMicrotasks(8);
    });
    await waitFor(() =>
      expect(
        context.result.current.devices.find((device) => device.device_id === 'UAV-001')
          ?.needsStateRequery,
      ).toBe(false),
    );
    expect(
      context.result.current.devices.find((device) => device.device_id === 'UAV-001')?.state
        ?.connected,
    ).toBe(false);

    context.unmount();
  });

  it('polls without overlap, ignores feedback storms, and refreshes on terminal transition', async () => {
    vi.useFakeTimers();
    const context = setupHook();
    const socket = context.sockets.sockets[0];
    if (socket === undefined) {
      throw new Error('socket missing');
    }
    await act(async () => {
      socket.emitReady();
      await flushMicrotasks();
    });
    expect(context.result.current.devices).toHaveLength(3);
    expect(context.result.current.tasks).toHaveLength(3);
    expect(context.api.calls.listDevices).toBe(1);
    expect(context.api.calls.listTasks).toBe(1);

    const pendingDevices = context.api.deferNext('listDevices');
    await act(async () => {
      vi.advanceTimersByTime(3_000);
      await flushMicrotasks();
    });
    expect(context.api.calls.listDevices).toBe(2);
    await act(async () => {
      vi.advanceTimersByTime(3_000);
      await flushMicrotasks();
    });
    expect(context.api.calls.listDevices).toBe(2);
    await act(async () => {
      pendingDevices.resolve(devicesFixture);
      await flushMicrotasks();
    });
    await act(async () => {
      vi.advanceTimersByTime(2_000);
      await flushMicrotasks();
    });
    expect(context.api.calls.listTasks).toBe(2);

    context.api.resetCalls();
    for (let revision = 10; revision <= 14; revision += 1) {
      await act(async () => {
        socket.emitMessage(
          JSON.stringify({
            type: 'task.state',
            data: {
              ...taskRunningEventFixture.data,
              revision: String(revision),
              feedback: { remaining_distance_m: 20 - revision },
            },
          }),
        );
        await flushMicrotasks();
      });
    }
    expect(context.api.calls.listDevices).toBe(0);

    await act(async () => {
      socket.emitMessage(
        JSON.stringify({
          type: 'task.state',
          data: {
            ...taskTerminalEventFixture.data,
            revision: '15',
          },
        }),
      );
      await flushMicrotasks();
    });
    expect(context.api.calls.listDevices).toBe(1);

    context.api.resetCalls();
    await act(async () => {
      context.result.current.refresh();
      await flushMicrotasks();
    });
    expect(context.api.calls.getFrames).toBe(1);
    expect(context.api.calls.listDevices).toBe(1);
    expect(context.api.calls.getTaskTypes).toBe(1);
    expect(context.api.calls.listTasks).toBe(1);
    expect(context.api.calls.refreshTaskResult).toBe(0);

    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await flushMicrotasks();
    });
    expect(context.api.calls.listDevices).toBe(2);
    expect(context.api.calls.refreshTaskResult).toBe(0);
    context.unmount();
  });

  it('re-reads snapshots on reconnect and cleans up socket and in-flight requests on unmount', async () => {
    vi.useFakeTimers();
    const context = setupHook();
    const firstSocket = context.sockets.sockets[0];
    if (firstSocket === undefined) {
      throw new Error('socket missing');
    }
    await act(async () => {
      firstSocket.emitReady();
      await flushMicrotasks();
    });
    expect(context.result.current.devices).toHaveLength(3);
    expect(context.api.calls.listDevices).toBe(1);

    await act(async () => {
      context.result.current.selectDevice('UAV-001');
      await flushMicrotasks();
    });
    expect(context.api.calls.getDevice).toBe(1);

    await act(async () => {
      firstSocket.emitClose();
      await flushMicrotasks();
    });
    expect(context.result.current.connectionStatus).toBe('unsynced');
    await act(async () => {
      vi.advanceTimersByTime(100);
      await flushMicrotasks();
    });
    expect(context.sockets.sockets).toHaveLength(2);
    const secondSocket = context.sockets.sockets[1];
    if (secondSocket === undefined) {
      throw new Error('reconnect socket missing');
    }
    await act(async () => {
      secondSocket.emitReady();
      await flushMicrotasks();
    });
    expect(context.api.calls.listDevices).toBe(2);
    expect(context.api.calls.getDevice).toBe(2);

    const inFlight = context.api.deferNext('listDevices');
    await act(async () => {
      context.result.current.refresh();
      await flushMicrotasks();
    });
    const signal = context.api.signals.listDevices?.at(-1);
    expect(signal).toBeDefined();

    act(() => {
      context.unmount();
    });
    await act(async () => {
      await flushMicrotasks();
    });
    expect(secondSocket.closed).toBe(true);
    expect(context.sockets.activeSockets()).toHaveLength(0);
    expect(signal?.aborted).toBe(true);
    inFlight.resolve(devicesFixture);
  });

  it('queues a newer task detail refresh when a terminal event arrives in flight', async () => {
    const context = setupHook();
    const socket = context.sockets.sockets[0];
    if (socket === undefined) {
      throw new Error('socket missing');
    }
    await act(async () => {
      socket.emitReady();
      await flushMicrotasks();
    });

    const taskId = '11111111-1111-4111-8111-111111111111';
    await act(async () => {
      socket.emitMessage(
        JSON.stringify({
          type: 'task.state',
          data: {
            ...taskRunningEventFixture.data,
            task_id: taskId,
            revision: '2',
          },
        }),
      );
      await flushMicrotasks();
    });

    const firstDetail = context.api.deferNext('getTask');
    const secondDetail = context.api.deferNext('getTask');
    await act(async () => {
      context.result.current.selectTask(taskId);
      await flushMicrotasks();
    });
    await waitFor(() => expect(context.api.calls.getTask).toBe(1));

    await act(async () => {
      socket.emitMessage(
        JSON.stringify({
          type: 'task.state',
          data: {
            ...taskRunningEventFixture.data,
            task_id: taskId,
            revision: '3',
          },
        }),
      );
      socket.emitMessage(
        JSON.stringify({
          type: 'task.state',
          data: {
            ...taskTerminalEventFixture.data,
            task_id: taskId,
            revision: '4',
          },
        }),
      );
      await flushMicrotasks();
    });
    await waitFor(() =>
      expect(context.result.current.selectedTask?.summary.status).toBe('SUCCEEDED'),
    );
    expect(context.result.current.selectedTask?.result).toBeNull();

    await act(async () => {
      firstDetail.resolve({
        ...runningTaskFixture,
        summary: {
          ...runningTaskFixture.summary,
          task_id: taskId,
          status: 'RUNNING',
          revision: '3',
        },
      });
      await flushMicrotasks(24);
    });
    await waitFor(() => expect(context.api.calls.getTask).toBe(2));

    await act(async () => {
      secondDetail.resolve({
        ...finishedTaskFixture,
        summary: {
          ...finishedTaskFixture.summary,
          task_id: taskId,
          status: 'SUCCEEDED',
          revision: '4',
        },
      });
      await flushMicrotasks(24);
    });
    await waitFor(() => expect(context.result.current.selectedTask?.detailRevision).toBe('4'));
    expect(context.result.current.selectedTask?.summary.status).toBe('SUCCEEDED');
    expect(context.result.current.selectedTask?.result).not.toBeNull();
    expect(context.api.calls.refreshTaskResult).toBe(0);
    context.unmount();
  });

  it('removes a selected task when detail lookup returns 404', async () => {
    const context = setupHook();
    const socket = context.sockets.sockets[0];
    if (socket === undefined) {
      throw new Error('socket missing');
    }
    await act(async () => {
      socket.emitReady();
      await flushMicrotasks();
    });
    const taskId = '008e305f-858a-40ff-97ca-367535e997e0';
    expect(context.result.current.tasks.some((task) => task.summary.task_id === taskId)).toBe(true);

    vi.spyOn(context.api, 'getTask').mockRejectedValue(
      new ApiError(404, 'TASK_NOT_FOUND', 'task not found'),
    );
    await act(async () => {
      context.result.current.selectTask(taskId);
      await flushMicrotasks();
    });
    expect(context.result.current.selectedTaskId).toBeNull();
    expect(context.result.current.unavailableTaskId).toBe(taskId);
    expect(context.result.current.taskDetailError).toBe('任务记录已过期或不可用');
    expect(context.result.current.tasks.some((task) => task.summary.task_id === taskId)).toBe(
      false,
    );
    context.unmount();
  });
});
