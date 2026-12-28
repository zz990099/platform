import type { SubmitTaskRequest } from '../api/types';

export interface MoveToRequestInput {
  deviceId: string;
  frameId: string;
  x: number;
  y: number;
  speedMps: number;
}

export function createRequestId(): string {
  return globalThis.crypto.randomUUID();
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
