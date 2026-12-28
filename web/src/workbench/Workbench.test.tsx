import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { StrictMode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '../api/client';
import { useWorkbenchStore } from '../state/store';
import { FakeGatewayApi, FakeSocketFactory } from '../test/fakes';
import { Workbench } from './Workbench';

function renderWorkbench(api: FakeGatewayApi, strict = false) {
  const sockets = new FakeSocketFactory();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const content = (
    <QueryClientProvider client={queryClient}>
      <Workbench
        api={api}
        webSocketFactory={sockets.create}
        eventUrl="ws://gateway.test/api/v1/events"
        reconnectBaseMs={100}
        reconnectMaxMs={200}
      />
    </QueryClientProvider>
  );
  const rendered = render(strict ? <StrictMode>{content}</StrictMode> : content);
  return { ...rendered, sockets, queryClient };
}

beforeEach(() => {
  useWorkbenchStore.getState().resetInteraction();
});

afterEach(() => {
  vi.useRealTimers();
});

describe('Workbench page states', () => {
  it('shows initial empty states, renders snapshots, and supports device/task selection', async () => {
    const api = new FakeGatewayApi();
    const rendered = renderWorkbench(api);
    const socket = rendered.sockets.sockets[0];
    if (socket === undefined) {
      throw new Error('socket missing');
    }

    expect(screen.getByText('暂无设备')).toBeInTheDocument();
    expect(screen.getByText('暂无任务')).toBeInTheDocument();
    expect(screen.getByText('选择设备或任务查看详情')).toBeInTheDocument();
    expect(screen.getByTestId('connection-status')).toHaveTextContent('连接中');

    await act(async () => {
      socket.emitReady();
      await Promise.resolve();
    });

    await screen.findByText('模拟无人机');
    await screen.findByText('008e305f-858a-40ff-97ca-367535e997e0');
    expect(screen.getByTestId('connection-status')).toHaveTextContent('已同步');
    expect(screen.getByTestId('current-frame')).toHaveTextContent('map1');

    fireEvent.click(screen.getByRole('button', { name: /模拟无人机/ }));
    expect(await screen.findByText('设备详情')).toBeInTheDocument();
    expect(screen.getByText('map2 (10, 5, 0) m')).toBeInTheDocument();

    const taskIdCell = screen.getByText('008e305f-858a-40ff-97ca-367535e997e0');
    const taskButton = taskIdCell.closest('button');
    if (taskButton === null) {
      throw new Error('task button missing');
    }
    fireEvent.click(taskButton);
    expect(await screen.findByText('任务详情')).toBeInTheDocument();
    rendered.unmount();
  });

  it('distinguishes empty, directory failure, stale, unknown, and unsynced states', async () => {
    const emptyApi = new FakeGatewayApi();
    emptyApi.devices = { devices: [] };
    emptyApi.tasks = { tasks: [] };
    const empty = renderWorkbench(emptyApi);
    const emptySocket = empty.sockets.sockets[0];
    if (emptySocket === undefined) {
      throw new Error('socket missing');
    }
    await act(async () => {
      emptySocket.emitReady();
      await Promise.resolve();
    });
    expect(await screen.findByText('暂无设备')).toBeInTheDocument();
    expect(screen.getByText('暂无任务')).toBeInTheDocument();
    empty.unmount();

    useWorkbenchStore.getState().resetInteraction();
    const failingApi = new FakeGatewayApi();
    vi.spyOn(failingApi, 'listDevices').mockRejectedValue(
      new ApiError(503, 'BUSY', 'device service busy'),
    );
    vi.spyOn(failingApi, 'listTasks').mockRejectedValue(
      new ApiError(503, 'BUSY', 'task service busy'),
    );
    vi.spyOn(failingApi, 'getFrames').mockRejectedValue(
      new ApiError(503, 'BUSY', 'frames unavailable'),
    );
    const failed = renderWorkbench(failingApi);
    const failedSocket = failed.sockets.sockets[0];
    if (failedSocket === undefined) {
      throw new Error('socket missing');
    }
    await act(async () => {
      failedSocket.emitReady();
      await Promise.resolve();
    });
    expect(await screen.findByText('设备目录不可用')).toBeInTheDocument();
    expect(screen.getByText('任务列表不可用')).toBeInTheDocument();
    expect(screen.getAllByText('Frame 配置不可用').length).toBeGreaterThan(0);
    failed.unmount();

    useWorkbenchStore.getState().resetInteraction();
    const liveApi = new FakeGatewayApi();
    const live = renderWorkbench(liveApi);
    const liveSocket = live.sockets.sockets[0];
    if (liveSocket === undefined) {
      throw new Error('socket missing');
    }
    await act(async () => {
      liveSocket.emitReady();
      await Promise.resolve();
    });
    await screen.findByText('模拟机器狗');
    expect(screen.getByText('离线')).toBeInTheDocument();
    expect(screen.getByText('占用未知')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /模拟无人机/ }));
    vi.spyOn(liveApi, 'listDevices').mockRejectedValue(
      new ApiError(503, 'BUSY', 'directory unavailable'),
    );
    fireEvent.click(screen.getByRole('button', { name: '刷新快照' }));
    await waitFor(() => expect(screen.getAllByText('状态过期').length).toBeGreaterThan(0));

    await act(async () => {
      liveSocket.emitError();
      await Promise.resolve();
    });
    expect(screen.getByTestId('connection-status')).toHaveTextContent('未同步（只读）');
    expect(screen.getByText('未同步：仅显示已有快照')).toBeInTheDocument();
    expect(screen.getByText('连接未同步：仅可查看已有快照')).toBeInTheDocument();
    live.unmount();
  });
});

describe('Workbench lifecycle', () => {
  it('does not leak sockets across StrictMode mount and repeated mounts', () => {
    vi.useFakeTimers();
    const api = new FakeGatewayApi();
    const first = renderWorkbench(api, true);
    expect(first.sockets.sockets).toHaveLength(2);
    expect(first.sockets.activeSockets()).toHaveLength(1);
    first.unmount();
    expect(first.sockets.activeSockets()).toHaveLength(0);

    const second = renderWorkbench(api);
    expect(second.sockets.sockets).toHaveLength(1);
    expect(second.sockets.activeSockets()).toHaveLength(1);
    second.unmount();
    expect(second.sockets.activeSockets()).toHaveLength(0);

    vi.advanceTimersByTime(10_000);
    expect(api.calls.listDevices).toBe(0);
    expect(api.calls.listTasks).toBe(0);
  });
});
