import type { DeviceState } from '../api/types';

export interface TrajectoryPoint {
  x: number;
  y: number;
  z: number;
  frame_id: string;
  observed_at: string;
  segment: number;
}

export interface DeviceTrajectory {
  points: TrajectoryPoint[];
  last: {
    observedAtMs: number;
    frameId: string;
    segment: number;
  } | null;
  segment: number;
}

export interface TrajectoryState {
  devices: Record<string, DeviceTrajectory>;
}

const MAX_TRAJECTORY_POINTS = 100;

export function createTrajectoryState(): TrajectoryState {
  return { devices: {} };
}

export function breakTrajectory(state: TrajectoryState, deviceId: string): TrajectoryState {
  const existing = state.devices[deviceId];
  if (existing === undefined || existing.last === null) {
    return state;
  }
  return {
    devices: {
      ...state.devices,
      [deviceId]: {
        ...existing,
        last: null,
        segment: existing.segment + 1,
      },
    },
  };
}

export function appendTrajectoryObservation(
  state: TrajectoryState,
  deviceId: string,
  deviceState: DeviceState | null,
): TrajectoryState {
  if (
    deviceState === null ||
    !deviceState.connected ||
    deviceState.pose === undefined ||
    deviceState.pose.position.local === undefined
  ) {
    return breakTrajectory(state, deviceId);
  }

  const position = deviceState.pose.position.local;
  if (deviceState.observed_at === undefined) {
    return state;
  }

  const observedAtMs = Date.parse(deviceState.observed_at);
  if (Number.isNaN(observedAtMs)) {
    return state;
  }

  const existing = state.devices[deviceId] ?? { points: [], last: null, segment: 1 };
  if (existing.last !== null && observedAtMs <= existing.last.observedAtMs) {
    return state;
  }

  const segment =
    existing.last !== null && existing.last.frameId !== position.frame_id
      ? existing.segment + 1
      : existing.segment;
  const point: TrajectoryPoint = {
    x: position.x,
    y: position.y,
    z: position.z,
    frame_id: position.frame_id,
    observed_at: deviceState.observed_at,
    segment,
  };
  const points = [...existing.points, point].slice(-MAX_TRAJECTORY_POINTS);

  return {
    devices: {
      ...state.devices,
      [deviceId]: {
        points,
        segment,
        last: {
          observedAtMs,
          frameId: position.frame_id,
          segment,
        },
      },
    },
  };
}
