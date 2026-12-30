import { describe, expect, it, vi } from 'vitest';

import {
  devicesFixture,
  deviceDetailFixture,
  finishedTaskFixture,
  framesFixture,
  taskListFixture,
  taskTypesFixture,
} from '../test/fixtures';
import { createGatewayApi, type ApiError } from './client';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === 'string') {
    return input;
  }
  return input instanceof URL ? input.href : input.url;
}

describe('Gateway HTTP client', () => {
  it('calls all ten HTTP routes without implicit retries', async () => {
    const fetchImpl = vi.fn<typeof fetch>((input, init) => {
      const url = requestUrl(input);
      if (url.endsWith('/api/v1/frames')) {
        return Promise.resolve(jsonResponse(framesFixture));
      }
      if (url.endsWith('/api/v1/devices')) {
        return Promise.resolve(jsonResponse(devicesFixture));
      }
      if (url.endsWith('/api/v1/devices/UAV-001')) {
        return Promise.resolve(jsonResponse(deviceDetailFixture('UAV-001')));
      }
      if (url.endsWith('/api/v1/task-types')) {
        return Promise.resolve(jsonResponse(taskTypesFixture));
      }
      if (url.includes('/api/v1/tasks?')) {
        return Promise.resolve(jsonResponse(taskListFixture));
      }
      if (url.endsWith('/api/v1/tasks/task-1/cancel')) {
        expect(init?.method).toBe('POST');
        return Promise.resolve(
          jsonResponse({
            ...finishedTaskFixture,
            summary: { ...finishedTaskFixture.summary },
          }),
        );
      }
      if (url.endsWith('/api/v1/tasks/task-1/refresh-result')) {
        expect(init?.method).toBe('POST');
        return Promise.resolve(jsonResponse(finishedTaskFixture));
      }
      if (url.endsWith('/api/v1/tasks/by-request/req-1')) {
        expect(init?.method ?? 'GET').toBe('GET');
        return Promise.resolve(jsonResponse(finishedTaskFixture));
      }
      if (url.endsWith('/api/v1/tasks/task-1')) {
        return Promise.resolve(jsonResponse(finishedTaskFixture));
      }
      if (url.endsWith('/api/v1/tasks') && init?.method === 'POST') {
        return Promise.resolve(jsonResponse(finishedTaskFixture, 202));
      }
      return Promise.reject(new Error(`unexpected request ${url}`));
    });
    const api = createGatewayApi({ fetchImpl });

    await expect(api.getFrames()).resolves.toEqual(framesFixture);
    await expect(api.listDevices()).resolves.toEqual(devicesFixture);
    await expect(api.getDevice('UAV-001')).resolves.toEqual(deviceDetailFixture('UAV-001'));
    await expect(api.getTaskTypes()).resolves.toEqual(taskTypesFixture);
    await expect(
      api.listTasks({ status: 'RUNNING', task_type: 'move_to', limit: 5 }),
    ).resolves.toEqual(taskListFixture);
    await expect(api.getTaskByRequestId('req-1')).resolves.toEqual(finishedTaskFixture);
    await expect(api.getTask('task-1')).resolves.toEqual(finishedTaskFixture);
    await expect(
      api.submitTask({
        request_id: 'f4a82459-82ec-49ee-80ca-3ccf7fa98e2e',
        task_type: 'move_to',
        params: { speed_mps: 1 },
      }),
    ).resolves.toEqual(finishedTaskFixture);
    await expect(api.cancelTask('task-1')).resolves.toEqual(finishedTaskFixture);
    await expect(api.refreshTaskResult('task-1')).resolves.toEqual(finishedTaskFixture);

    const taskListCall = fetchImpl.mock.calls.find(([input]) =>
      requestUrl(input).includes('status=RUNNING'),
    );
    expect(taskListCall?.[0] === undefined ? undefined : requestUrl(taskListCall[0])).toBe(
      '/api/v1/tasks?status=RUNNING&task_type=move_to&limit=5',
    );
    expect(fetchImpl).toHaveBeenCalledTimes(10);
  });

  it('omits zero limits and maps structured HTTP errors', async () => {
    const fetchImpl = vi.fn<typeof fetch>((input) => {
      if (requestUrl(input).endsWith('/api/v1/tasks')) {
        return Promise.resolve(jsonResponse({ tasks: [] }));
      }
      return Promise.resolve(
        jsonResponse({ code: 'REQUEST_CONFLICT', message: 'conflict', field: 'request_id' }, 409),
      );
    });
    const api = createGatewayApi({ fetchImpl });
    await expect(api.listTasks({ limit: 0 })).resolves.toEqual({ tasks: [] });
    const firstRequest = fetchImpl.mock.calls[0]?.[0];
    expect(firstRequest === undefined ? undefined : requestUrl(firstRequest)).toBe('/api/v1/tasks');

    await expect(api.getTask('task-1')).rejects.toMatchObject({
      name: 'ApiError',
      status: 409,
      code: 'REQUEST_CONFLICT',
      message: 'conflict',
      field: 'request_id',
    } satisfies Partial<ApiError>);
  });

  it('maps malformed, network, aborted, and invalid payload responses', async () => {
    const malformed = createGatewayApi({
      fetchImpl: vi.fn<typeof fetch>(() =>
        Promise.resolve(new Response('not-json', { status: 500 })),
      ),
    });
    await expect(malformed.getFrames()).rejects.toMatchObject({
      code: 'INVALID_RESPONSE',
    });

    const nonErrorBody = createGatewayApi({
      fetchImpl: vi.fn<typeof fetch>(() =>
        Promise.resolve(jsonResponse({ unexpected: true }, 502)),
      ),
    });
    await expect(nonErrorBody.getFrames()).rejects.toMatchObject({
      code: 'HTTP_502',
    });

    const network = createGatewayApi({
      fetchImpl: vi.fn<typeof fetch>(() => Promise.reject(new TypeError('network down'))),
    });
    await expect(network.getFrames()).rejects.toMatchObject({
      code: 'NETWORK_ERROR',
    });

    const aborted = createGatewayApi({
      fetchImpl: vi.fn<typeof fetch>(() =>
        Promise.reject(new DOMException('aborted', 'AbortError')),
      ),
    });
    await expect(aborted.getFrames()).rejects.toMatchObject({
      code: 'ABORTED',
    });

    const invalidPayload = createGatewayApi({
      fetchImpl: vi.fn<typeof fetch>(() =>
        Promise.resolve(jsonResponse({ default_frame: 'map1' })),
      ),
    });
    await expect(invalidPayload.getFrames()).rejects.toMatchObject({
      code: 'INVALID_RESPONSE',
    });
  });
});
