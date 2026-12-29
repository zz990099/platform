import { describe, expect, it, vi } from 'vitest';

import { ApiError } from '../api/client';
import { buildMoveToRequest, createRequestId } from './requests';
import { classifyTaskWriteFailure } from './writeOutcome';

const REQUEST_ID = 'f4a82459-82ec-49ee-80ca-3ccf7fa98e2e';

describe('task requests', () => {
  it('builds the immutable move_to payload in the original frame with z=0', () => {
    expect(
      buildMoveToRequest(
        {
          deviceId: 'UAV-001',
          frameId: 'map2',
          x: 20,
          y: 35,
          speedMps: 1,
        },
        REQUEST_ID,
      ),
    ).toEqual({
      request_id: REQUEST_ID,
      task_type: 'move_to',
      params: {
        device_id: 'UAV-001',
        target: {
          local: {
            frame_id: 'map2',
            x: 20,
            y: 35,
            z: 0,
          },
        },
        speed_mps: 1,
      },
    });
  });

  it('creates a UUID request id through the browser crypto API', () => {
    const spy = vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(REQUEST_ID);
    expect(createRequestId()).toBe(REQUEST_ID);
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it('creates an RFC 4122 UUID v4 when randomUUID is unavailable in a LAN HTTP context', () => {
    const source = Uint8Array.from({ length: 16 }, (_, index) => index);
    const getRandomValues = vi.fn((target: Uint8Array) => {
      target.set(source);
      return target;
    });
    vi.stubGlobal('crypto', { getRandomValues, randomUUID: undefined });
    try {
      expect(createRequestId()).toBe('00010203-0405-4607-8809-0a0b0c0d0e0f');
      expect(getRandomValues).toHaveBeenCalledTimes(1);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('refuses to create an empty request id without a cryptographic random source', () => {
    vi.stubGlobal('crypto', { getRandomValues: undefined, randomUUID: undefined });
    try {
      expect(() => createRequestId()).toThrow('browser cryptographic random source is unavailable');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('refuses to create an empty request id when the browser crypto object is unavailable', () => {
    vi.stubGlobal('crypto', undefined);
    try {
      expect(() => createRequestId()).toThrow('browser cryptographic random source is unavailable');
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe('task write failure classification', () => {
  it('treats explicit gateway rejections as confirmed failures', () => {
    for (const [status, code] of [
      [400, 'INVALID_REQUEST'],
      [409, 'REQUEST_CONFLICT'],
      [422, 'INVALID_TASK_PARAMS'],
      [503, 'BUSY'],
    ] as const) {
      expect(classifyTaskWriteFailure(new ApiError(status, code, 'rejected'), 'submit')).toEqual({
        code,
        message: 'rejected',
        status,
        unknown: false,
      });
    }
  });

  it('marks network and server failure statuses as unknown write outcomes', () => {
    for (const [status, code] of [
      [0, 'NETWORK_ERROR'],
      [500, 'INTERNAL_ERROR'],
      [502, 'BAD_GATEWAY'],
      [504, 'TIMEOUT'],
    ] as const) {
      expect(classifyTaskWriteFailure(new ApiError(status, code, 'unknown'), 'submit')).toEqual({
        code,
        message: 'unknown',
        status,
        unknown: true,
      });
    }
  });

  it('uses operation-specific messages for unexpected errors', () => {
    expect(classifyTaskWriteFailure(new Error('boom'), 'submit')).toEqual({
      code: 'UNKNOWN_ERROR',
      message: '任务提交结果未知，请人工核实',
      status: 0,
      unknown: true,
    });
    expect(classifyTaskWriteFailure(new Error('boom'), 'cancel')).toEqual({
      code: 'UNKNOWN_ERROR',
      message: '取消请求结果未知，请刷新任务核实',
      status: 0,
      unknown: true,
    });
    expect(classifyTaskWriteFailure(new Error('boom'), 'refresh')).toEqual({
      code: 'UNKNOWN_ERROR',
      message: '结果恢复请求状态未知，请刷新任务核实',
      status: 0,
      unknown: true,
    });
  });
});
