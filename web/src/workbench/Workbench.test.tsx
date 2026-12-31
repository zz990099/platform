import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { StrictMode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '../api/client';
import { useWorkbenchStore } from '../state/store';
import { FakeGatewayApi, FakeSocketFactory } from '../test/fakes';
import { makeDeviceState, runningTaskFixture } from '../test/fixtures';
import { Workbench } from './Workbench';

function getButton(name: string | RegExp): HTMLButtonElement {
  const button = screen.getByText(name).closest('button');
  if (button === null) {
    throw new Error(`button missing for ${String(name)}`);
  }
  expect(button).toHaveAccessibleName(name);
  return button;
}

function getButtonWithin(container: HTMLElement, name: string | RegExp): HTMLButtonElement {
  const button = within(container).getByText(name).closest('button');
  if (button === null) {
    throw new Error(`button missing for ${String(name)}`);
  }
  expect(button).toHaveAccessibleName(name);
  return button;
}

function queryButton(name: string | RegExp): HTMLButtonElement | null {
  const button = screen.queryByText(name)?.closest('button') ?? null;
  if (button !== null) {
    expect(button).toHaveAccessibleName(name);
  }
  return button;
}

function renderWorkbench(
  api: FakeGatewayApi,
  strict = false,
  refresh: { deviceRefreshMs?: number; taskRefreshMs?: number } = {},
) {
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
        deviceRefreshMs={refresh.deviceRefreshMs ?? 60_000}
        taskRefreshMs={refresh.taskRefreshMs ?? 60_000}
      />
    </QueryClientProvider>
  );
  const rendered = render(strict ? <StrictMode>{content}</StrictMode> : content);
  return { ...rendered, sockets, queryClient };
}

async function emitSocketEvent(
  socket: NonNullable<FakeSocketFactory['sockets'][number]>,
  event: unknown,
): Promise<void> {
  await act(async () => {
    socket.emitMessage(JSON.stringify(event));
    await Promise.resolve();
    await Promise.resolve();
  });
}

async function flushMicrotasks(turns = 10): Promise<void> {
  for (let index = 0; index < turns; index += 1) {
    await Promise.resolve();
  }
}

async function readyWorkbench(api: FakeGatewayApi) {
  const rendered = renderWorkbench(api);
  const socket = rendered.sockets.sockets[0];
  if (socket === undefined) {
    throw new Error('socket missing');
  }
  await act(async () => {
    socket.emitReady();
    await Promise.resolve();
  });
  await screen.findByText('模拟无人机', {}, { timeout: 5_000 });
  return { ...rendered, socket };
}

async function beginUavPicking(): Promise<void> {
  fireEvent.click(getButton(/模拟无人机/));
  fireEvent.click(getButton('开始导航'));
  await waitFor(() => expect(screen.getByTestId('current-frame')).toHaveTextContent('map2'));
  expect(useWorkbenchStore.getState().pickingDeviceId).toBe('UAV-001');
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

    fireEvent.click(getButton(/模拟无人机/));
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

  it('renders empty device and task states', async () => {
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
  });

  it('distinguishes directory, task, and frame load failures', async () => {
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
  });

  it('keeps last snapshots while marking them stale and unsynced', async () => {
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

    fireEvent.click(getButton(/模拟无人机/));
    vi.spyOn(liveApi, 'listDevices').mockRejectedValue(
      new ApiError(503, 'BUSY', 'directory unavailable'),
    );
    fireEvent.click(getButton('刷新快照'));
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

  it('shows per-frame visibility and switches unreachable devices to their source frame', async () => {
    const api = new FakeGatewayApi();
    const rendered = renderWorkbench(api);
    const socket = rendered.sockets.sockets[0];
    if (socket === undefined) {
      throw new Error('socket missing');
    }
    await act(async () => {
      socket.emitReady();
      await Promise.resolve();
    });
    await screen.findByText('模拟无人机');
    await waitFor(() => expect(screen.getByTestId('current-frame')).toHaveTextContent('map1'));
    expect(screen.getAllByText('当前系可见')).toHaveLength(2);
    expect(screen.getAllByText('当前系不可见')).toHaveLength(1);

    fireEvent.click(getButton(/模拟机器狗/));
    await waitFor(() => expect(screen.getByTestId('current-frame')).toHaveTextContent('map3'));
    expect(screen.getAllByText('当前系可见')).toHaveLength(1);
    expect(screen.getAllByText('当前系不可见')).toHaveLength(2);
    expect(screen.getByText('map3 (20, 30, 0) m')).toBeInTheDocument();
    expect(screen.getAllByText('map3 (20.00, 30.00, 0.00) m').length).toBeGreaterThan(0);

    fireEvent.change(screen.getByLabelText('切换视图'), { target: { value: 'map1' } });
    await waitFor(() => expect(screen.getByTestId('current-frame')).toHaveTextContent('map1'));
    expect(screen.getByText('在 map1 不可见')).toBeInTheDocument();
    expect(screen.getAllByText('当前系可见')).toHaveLength(2);
    rendered.unmount();
  });

  it('selects visible devices without changing frames and restores per-frame viewports', async () => {
    const { unmount } = await readyWorkbench(new FakeGatewayApi());
    await waitFor(() => expect(screen.getByTestId('current-frame')).toHaveTextContent('map1'));
    fireEvent.click(getButton(/模拟无人机/));
    await waitFor(() => expect(screen.getByTestId('current-frame')).toHaveTextContent('map1'));
    expect(screen.getByText('map1 (95.00, 30.00, 5.00) m')).toBeInTheDocument();
    expect(screen.getByText('90.0°')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('切换视图'), { target: { value: 'map2' } });
    await waitFor(() => expect(screen.getByTestId('current-frame')).toHaveTextContent('map2'));
    expect(screen.getByText('map2 (10.00, 5.00, 0.00) m')).toBeInTheDocument();
    await waitFor(() => {
      expect(Object.keys(useWorkbenchStore.getState().viewports)).toEqual(
        expect.arrayContaining(['map1', 'map2']),
      );
    });
    unmount();
  });

  it('keeps a draft on same-frame movement and invalidates it on view change', async () => {
    const { socket, unmount } = await readyWorkbench(new FakeGatewayApi());
    await beginUavPicking();
    expect(screen.getAllByText(/点击画布在 map2 选择目标点/).length).toBeGreaterThan(0);

    act(() => {
      useWorkbenchStore.getState().setDraftPoint(20, 35);
    });
    expect(useWorkbenchStore.getState().draftTarget).toMatchObject({
      deviceId: 'UAV-001',
      frameId: 'map2',
      x: 20,
      y: 35,
      z: 0,
    });
    expect(
      screen.getByText('预览目标 map2 (20.00, 35.00, 0.00) m（仅预览，尚未提交）'),
    ).toBeInTheDocument();

    const moved = makeDeviceState({
      device_id: 'UAV-001',
      connected: true,
      observed_at: '2026-12-26T10:00:10Z',
      pose: {
        position: { local: { frame_id: 'map2', x: 12, y: 6, z: 0 } },
        orientation: { x: 0, y: 0, z: 0, w: 1 },
      },
    });
    await emitSocketEvent(socket, { type: 'device.state', data: moved });
    await waitFor(() =>
      expect(screen.getAllByText(/map2 \(12\.00, 6\.00, 0\.00\) m/).length).toBeGreaterThan(0),
    );
    expect(useWorkbenchStore.getState().draftTarget).toMatchObject({ x: 20, y: 35 });

    fireEvent.change(screen.getByLabelText('切换视图'), { target: { value: 'map1' } });
    await waitFor(() =>
      expect(useWorkbenchStore.getState().draftInvalidation).toBe('VIEW_CHANGED'),
    );
    expect(screen.getByText('视图已切换，选点草稿已失效')).toBeInTheDocument();
    unmount();
  });

  it('invalidates a draft when the device goes offline', async () => {
    const { socket, unmount } = await readyWorkbench(new FakeGatewayApi());
    await beginUavPicking();
    act(() => {
      useWorkbenchStore.getState().setDraftPoint(20, 35);
    });
    expect(useWorkbenchStore.getState().draftTarget).not.toBeNull();
    const offlineData = makeDeviceState({
      device_id: 'UAV-001',
      connected: false,
      observed_at: '2026-12-26T10:00:20Z',
      pose: {
        position: { local: { frame_id: 'map2', x: 12, y: 6, z: 0 } },
        orientation: { x: 0, y: 0, z: 0, w: 1 },
      },
    });
    await emitSocketEvent(socket, { type: 'device.state', data: offlineData });
    await waitFor(() =>
      expect(useWorkbenchStore.getState().draftInvalidation).toBe('DEVICE_OFFLINE'),
    );
    expect(screen.getByText('设备已离线，选点草稿已失效')).toBeInTheDocument();
    unmount();
  });

  it('invalidates a draft when the device changes its localization frame', async () => {
    const { socket, unmount } = await readyWorkbench(new FakeGatewayApi());
    await beginUavPicking();
    act(() => {
      useWorkbenchStore.getState().setDraftPoint(20, 35);
    });
    expect(useWorkbenchStore.getState().draftTarget).not.toBeNull();
    await emitSocketEvent(socket, {
      type: 'device.state',
      data: makeDeviceState({
        device_id: 'UAV-001',
        connected: true,
        observed_at: '2026-12-26T10:00:10Z',
        pose: {
          position: { local: { frame_id: 'map1', x: 12, y: 6, z: 0 } },
          orientation: { x: 0, y: 0, z: 0, w: 1 },
        },
      }),
    });
    await waitFor(() =>
      expect(useWorkbenchStore.getState().draftInvalidation).toBe('FRAME_CHANGED'),
    );
    expect(screen.getByText('设备定位 Frame 已变化，选点草稿已失效')).toBeInTheDocument();
    unmount();
  });

  it('cancels a draft with Escape', async () => {
    const { unmount } = await readyWorkbench(new FakeGatewayApi());
    await beginUavPicking();
    act(() => {
      useWorkbenchStore.getState().setDraftPoint(20, 35);
    });
    fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => expect(useWorkbenchStore.getState().draftInvalidation).toBe('CANCELLED'));
    expect(screen.getByText('已取消选点')).toBeInTheDocument();
    unmount();
  });

  it('clears a draft when the connection becomes unsynced', async () => {
    const { socket, unmount } = await readyWorkbench(new FakeGatewayApi());
    await beginUavPicking();
    act(() => {
      useWorkbenchStore.getState().setDraftPoint(20, 35);
    });
    await act(async () => {
      socket.emitError();
      await Promise.resolve();
    });
    await waitFor(() =>
      expect(useWorkbenchStore.getState().draftInvalidation).toBe('CONNECTION_UNSYNCED'),
    );
    expect(screen.getByText('连接未同步，选点草稿已失效')).toBeInTheDocument();
    unmount();
  });

  it('submits one immutable move_to request on rapid double click and selects the returned task', async () => {
    const api = new FakeGatewayApi();
    const { unmount } = await readyWorkbench(api);
    await beginUavPicking();
    act(() => {
      useWorkbenchStore.getState().setDraftPoint(20, 35);
    });
    const xInput = screen.getByLabelText('目标 X (m)');
    fireEvent.change(xInput, { target: { value: '21' } });
    fireEvent.blur(xInput);
    expect(useWorkbenchStore.getState().draftTarget?.x).toBe(21);
    fireEvent.change(xInput, { target: { value: '20' } });
    fireEvent.blur(xInput);
    fireEvent.change(screen.getByLabelText('速度 (m/s)'), { target: { value: '1' } });
    const pendingSubmission = api.deferNext('submitTask');
    const taskId = '11111111-1111-4111-8111-111111111111';
    const submittedTask = {
      ...runningTaskFixture,
      summary: {
        ...runningTaskFixture.summary,
        task_id: taskId,
        revision: '1',
      },
    };
    api.taskDetails.set(taskId, submittedTask);

    const submit = getButton('确认发送');
    act(() => {
      submit.click();
      submit.click();
    });
    expect(api.calls.submitTask).toBe(1);
    expect(api.submittedRequests).toHaveLength(1);
    const request = api.submittedRequests[0];
    expect(request).toBeDefined();
    if (request === undefined) {
      throw new Error('submitted request missing');
    }
    expect(request.request_id).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    );
    expect(request).toMatchObject({
      task_type: 'move_to',
      params: {
        device_id: 'UAV-001',
        target: {
          local: { frame_id: 'map2', x: 20, y: 35, z: 0 },
        },
        speed_mps: 1,
      },
    });

    await act(async () => {
      pendingSubmission.resolve(submittedTask);
      await flushMicrotasks();
    });
    expect(await screen.findByText('任务详情')).toBeInTheDocument();
    expect(useWorkbenchStore.getState()).toMatchObject({
      selectedTaskId: taskId,
      detailKind: 'task',
      draftTarget: null,
      submissionInFlight: false,
      pendingSubmission: null,
    });
    expect(screen.getAllByText('RUNNING').length).toBeGreaterThan(0);
    unmount();
  });

  it('preserves an unknown submission and verifies by ID without resubmitting', async () => {
    const api = new FakeGatewayApi();
    const { unmount } = await readyWorkbench(api);
    await beginUavPicking();
    act(() => {
      useWorkbenchStore.getState().setDraftPoint(20, 35);
    });
    const firstSubmit = api.deferNext('submitTask');
    fireEvent.click(getButton('确认发送'));
    expect(api.calls.submitTask).toBe(1);
    await act(async () => {
      firstSubmit.reject(new ApiError(504, 'GATEWAY_TIMEOUT', 'submission timed out'));
      await flushMicrotasks();
    });

    expect(await screen.findByText('任务提交结果未知，请人工核实')).toBeInTheDocument();
    expect(screen.getByText('submission timed out')).toBeInTheDocument();
    expect(getButton('确认发送')).toBeDisabled();
    expect(api.calls.submitTask).toBe(1);
    const originalRequest = api.submittedRequests[0];
    if (originalRequest === undefined) {
      throw new Error('original request missing');
    }
    expect(useWorkbenchStore.getState().pendingSubmission).toBe(originalRequest);

    const lookup = vi.spyOn(api, 'getTaskByRequestId');
    for (const error of [new ApiError(404, 'TASK_NOT_FOUND', 'expired'), new Error('offline')]) {
      lookup.mockRejectedValueOnce(error);
      fireEvent.click(getButton('只读核实原请求'));
      await waitFor(() => expect(useWorkbenchStore.getState().submissionInFlight).toBe(false));
      expect(screen.getByText(/无法核实原请求/)).toBeInTheDocument();
      expect(useWorkbenchStore.getState().pendingSubmission).toBe(originalRequest);
      expect(api.calls.submitTask).toBe(1);
    }
    const verification = api.deferNext('getTaskByRequestId');
    const taskId = '22222222-2222-4222-8222-222222222222';
    const submittedTask = {
      ...runningTaskFixture,
      summary: {
        ...runningTaskFixture.summary,
        task_id: taskId,
        revision: '1',
      },
    };
    api.taskDetails.set(taskId, submittedTask);
    fireEvent.click(getButton('只读核实原请求'));
    expect(api.calls.submitTask).toBe(1);
    expect(api.verifiedRequestIds).toEqual([originalRequest.request_id]);

    await act(async () => {
      verification.resolve(submittedTask);
      await flushMicrotasks();
    });
    expect(await screen.findByText('任务详情')).toBeInTheDocument();
    expect(useWorkbenchStore.getState().pendingSubmission).toBeNull();
    unmount();
  });

  it('keeps cancel and explicit result refresh independent and preserves server status', async () => {
    const api = new FakeGatewayApi();
    const taskId = '7b2e8a55-3bbd-4f0e-9c7e-2b8f64a1d111';
    const initialTask = {
      ...runningTaskFixture,
      summary: {
        ...runningTaskFixture.summary,
        task_id: taskId,
        status: 'RUNNING' as const,
        revision: '9',
      },
    };
    api.taskDetails.set(taskId, initialTask);
    const { unmount } = await readyWorkbench(api);
    const taskCell = await screen.findByText(taskId);
    const taskButton = taskCell.closest('button');
    if (taskButton === null) {
      throw new Error('running task button missing');
    }
    fireEvent.click(taskButton);
    expect(await screen.findByText('任务详情')).toBeInTheDocument();

    const cancelDeferred = api.deferNext('cancelTask');
    const refreshDeferred = api.deferNext('refreshTaskResult');
    const cancelButton = getButton('取消任务');
    act(() => {
      cancelButton.click();
      cancelButton.click();
    });
    expect(api.calls.cancelTask).toBe(1);
    await waitFor(() => expect(getButton(/取消任务/)).toBeDisabled());
    const refreshButton = getButton('重新获取结果');
    act(() => {
      refreshButton.click();
      refreshButton.click();
    });
    expect(api.calls.refreshTaskResult).toBe(1);

    await act(async () => {
      refreshDeferred.resolve({
        ...initialTask,
        summary: {
          ...initialTask.summary,
          revision: '10',
          reason: 'RESULT_TIMEOUT',
        },
      });
      await flushMicrotasks();
    });
    expect(await screen.findByText('结果等待超时，可显式重新获取结果')).toBeInTheDocument();
    expect(getButton(/取消任务/)).toBeDisabled();
    expect(getButton('重新获取结果')).toBeEnabled();

    await act(async () => {
      cancelDeferred.resolve({
        ...initialTask,
        summary: {
          ...initialTask.summary,
          status: 'CANCELING',
          revision: '11',
        },
      });
      await flushMicrotasks();
    });
    expect((await screen.findAllByText('CANCELING')).length).toBeGreaterThan(0);
    expect(queryButton(/取消任务/)).not.toBeInTheDocument();
    expect(getButton('重新获取结果')).toBeEnabled();
    expect(api.calls.cancelTask).toBe(1);
    expect(api.calls.refreshTaskResult).toBe(1);
    unmount();
  });

  it('hides navigation when the backend task type registry is empty', async () => {
    const api = new FakeGatewayApi();
    api.taskTypes = { types: [] };
    const { unmount } = await readyWorkbench(api);
    fireEvent.click(getButton(/模拟无人机/));
    expect(queryButton('开始导航')).not.toBeInTheDocument();
    expect(screen.getByText('任务入口不可用：后端未登记该任务类型')).toBeInTheDocument();
    unmount();
  });

  it('keeps the draft after a confirmed submission rejection', async () => {
    const api = new FakeGatewayApi();
    const { unmount } = await readyWorkbench(api);
    await beginUavPicking();
    act(() => {
      useWorkbenchStore.getState().setDraftPoint(20, 35);
    });
    const submission = api.deferNext('submitTask');
    fireEvent.click(getButton('确认发送'));
    await act(async () => {
      submission.reject(new ApiError(422, 'INVALID_TASK_PARAMS', 'speed rejected'));
      await flushMicrotasks();
    });
    expect(await screen.findByText('speed rejected')).toBeInTheDocument();
    expect(useWorkbenchStore.getState()).toMatchObject({
      submissionInFlight: false,
      pendingSubmission: null,
      submissionError: 'speed rejected',
      draftTarget: { x: 20, y: 35 },
    });
    expect(getButton('确认发送')).toBeEnabled();
    expect(api.calls.submitTask).toBe(1);
    unmount();
  });

  it('surfaces cancel/refresh failures without changing status and removes a 404 task', async () => {
    const api = new FakeGatewayApi();
    const taskId = '7b2e8a55-3bbd-4f0e-9c7e-2b8f64a1d111';
    const initialTask = {
      ...runningTaskFixture,
      summary: {
        ...runningTaskFixture.summary,
        task_id: taskId,
        status: 'RUNNING' as const,
        revision: '9',
      },
    };
    api.taskDetails.set(taskId, initialTask);
    const { unmount } = await readyWorkbench(api);
    const taskButton = (await screen.findByText(taskId)).closest('button');
    if (taskButton === null) {
      throw new Error('running task button missing');
    }
    fireEvent.click(taskButton);
    expect(await screen.findByText('任务详情')).toBeInTheDocument();

    const cancelDeferred = api.deferNext('cancelTask');
    fireEvent.click(getButton('取消任务'));
    await act(async () => {
      cancelDeferred.reject(new ApiError(503, 'BUSY', 'cancel unavailable'));
      await flushMicrotasks();
    });
    expect(await screen.findByText('cancel unavailable')).toBeInTheDocument();
    expect(getButton('取消任务')).toBeEnabled();
    expect(useWorkbenchStore.getState().selectedTaskId).toBe(taskId);

    const refreshDeferred = api.deferNext('refreshTaskResult');
    fireEvent.click(getButton('重新获取结果'));
    await act(async () => {
      refreshDeferred.reject(new ApiError(404, 'TASK_NOT_FOUND', 'task gone'));
      await flushMicrotasks();
    });
    await waitFor(() => expect(useWorkbenchStore.getState().unavailableTaskId).toBe(taskId));
    expect(screen.getByText(`任务 ${taskId} 已不可用或已过期`)).toBeInTheDocument();
    expect(api.calls.cancelTask).toBe(1);
    expect(api.calls.refreshTaskResult).toBe(1);
    unmount();
  });

  it('keeps independent cancel in-flight markers when two task actions overlap', async () => {
    const api = new FakeGatewayApi();
    const firstId = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
    const secondId = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
    const firstTask = {
      ...runningTaskFixture,
      summary: {
        ...runningTaskFixture.summary,
        task_id: firstId,
        status: 'RUNNING' as const,
        revision: '1',
      },
    };
    const secondTask = {
      ...runningTaskFixture,
      summary: {
        ...runningTaskFixture.summary,
        task_id: secondId,
        status: 'RUNNING' as const,
        revision: '1',
      },
    };
    api.tasks = { tasks: [firstTask.summary, secondTask.summary] };
    api.taskDetails.set(firstId, firstTask);
    api.taskDetails.set(secondId, secondTask);
    const { unmount } = await readyWorkbench(api);

    const selectTask = async (taskId: string): Promise<void> => {
      const cell = await screen.findByText(taskId);
      const button = cell.closest('button');
      if (button === null) {
        throw new Error('task button missing');
      }
      fireEvent.click(button);
      await waitFor(() => expect(useWorkbenchStore.getState().selectedTaskId).toBe(taskId));
      expect(await screen.findByText('任务详情')).toBeInTheDocument();
    };

    await selectTask(firstId);
    const firstCancel = api.deferNext('cancelTask');
    fireEvent.click(getButton('取消任务'));
    await selectTask(secondId);
    const secondCancel = api.deferNext('cancelTask');
    fireEvent.click(getButton('取消任务'));
    await selectTask(firstId);
    const details = screen.getByRole('region', { name: '任务详情' });
    await waitFor(() => expect(within(details).getByText(firstId)).toBeInTheDocument());
    expect(getButtonWithin(details, '取消任务')).toBeDisabled();
    expect(api.calls.cancelTask).toBe(2);

    await act(async () => {
      firstCancel.resolve({
        ...firstTask,
        summary: { ...firstTask.summary, status: 'CANCELING', revision: '2' },
      });
      secondCancel.resolve({
        ...secondTask,
        summary: { ...secondTask.summary, status: 'CANCELING', revision: '2' },
      });
      await flushMicrotasks();
    });
    expect(queryButton('取消任务')).not.toBeInTheDocument();
    unmount();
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
