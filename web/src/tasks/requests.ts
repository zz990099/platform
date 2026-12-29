import type { SubmitTaskRequest } from '../api/types';

export interface MoveToRequestInput {
  deviceId: string;
  frameId: string;
  x: number;
  y: number;
  speedMps: number;
}

function uuidFromBytes(bytes: Uint8Array): string {
  bytes[6] = (bytes[6]! & 0x0f) | 0x40;
  bytes[8] = (bytes[8]! & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
  return [
    hex.slice(0, 8),
    hex.slice(8, 12),
    hex.slice(12, 16),
    hex.slice(16, 20),
    hex.slice(20),
  ].join('-');
}

export function createRequestId(): string {
  const cryptoApi = globalThis.crypto as Partial<Crypto> | undefined;
  if (typeof cryptoApi?.randomUUID === 'function') {
    return cryptoApi.randomUUID();
  }
  if (typeof cryptoApi?.getRandomValues !== 'function') {
    throw new Error('browser cryptographic random source is unavailable');
  }
  const bytes = new Uint8Array(16);
  cryptoApi.getRandomValues(bytes);
  return uuidFromBytes(bytes);
}

export function buildMoveToRequest(
  input: MoveToRequestInput,
  requestId = createRequestId(),
): SubmitTaskRequest {
  return {
    request_id: requestId,
    task_type: 'move_to',
    params: {
      device_id: input.deviceId,
      target: {
        local: {
          frame_id: input.frameId,
          x: input.x,
          y: input.y,
          z: 0,
        },
      },
      speed_mps: input.speedMps,
    },
  };
}
