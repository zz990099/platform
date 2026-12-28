import { describe, expect, it } from 'vitest';

import type { DeviceState } from '../api/types';
import { makeDeviceState } from '../test/fixtures';
import { appendTrajectoryObservation, breakTrajectory, createTrajectoryState } from './trajectory';

function observedState(
  index: number,
  frameId = 'map2',
  overrides: Partial<DeviceState> = {},
): DeviceState {
  return makeDeviceState({
    observed_at: new Date(Date.UTC(2026, 11, 26, 10, 0, 0) + index * 1_000).toISOString(),
    pose: {
      position: {
        local: {
          frame_id: frameId,
          x: 10 + index,
          y: 5 + index,
          z: 0.5 + index,
        },
      },
      orientation: { x: 0, y: 0, z: 0, w: 1 },
    },
    ...overrides,
  });
}

describe('device trajectory sampling', () => {
  it('keeps at most the latest 100 raw XYZ observations', () => {
    let trajectory = createTrajectoryState();
    for (let index = 0; index < 101; index += 1) {
      trajectory = appendTrajectoryObservation(trajectory, 'UAV-001', observedState(index));
    }
    const points = trajectory.devices['UAV-001']?.points ?? [];
    expect(points).toHaveLength(100);
    expect(points[0]).toMatchObject({
      x: 11,
      y: 6,
      z: 1.5,
      frame_id: 'map2',
    });
    expect(points[99]?.x).toBe(110);
    expect(points[99]?.observed_at).toBe('2026-12-26T10:01:40.000Z');
  });

  it('does not append duplicates, late samples, or re-rendered snapshots', () => {
    let trajectory = createTrajectoryState();
    const first = observedState(2);
    trajectory = appendTrajectoryObservation(trajectory, 'UAV-001', first);
    const afterFirst = trajectory;

    expect(appendTrajectoryObservation(trajectory, 'UAV-001', first)).toBe(afterFirst);
    expect(appendTrajectoryObservation(trajectory, 'UAV-001', observedState(1))).toBe(afterFirst);
    expect(appendTrajectoryObservation(trajectory, 'UAV-001', observedState(2, 'map1'))).toBe(
      afterFirst,
    );
    expect(trajectory.devices['UAV-001']?.points).toHaveLength(1);
  });

  it('starts a new segment on frame changes, offline states, and lost positions', () => {
    let trajectory = createTrajectoryState();
    trajectory = appendTrajectoryObservation(trajectory, 'UAV-001', observedState(0, 'map2'));
    trajectory = appendTrajectoryObservation(trajectory, 'UAV-001', observedState(1, 'map1'));
    expect(trajectory.devices['UAV-001']?.points.map((point) => point.segment)).toEqual([1, 2]);

    trajectory = appendTrajectoryObservation(
      trajectory,
      'UAV-001',
      observedState(2, 'map1', { connected: false }),
    );
    expect(trajectory.devices['UAV-001']?.last).toBeNull();
    expect(trajectory.devices['UAV-001']?.segment).toBe(3);

    const repeatedBreak = appendTrajectoryObservation(
      trajectory,
      'UAV-001',
      observedState(3, 'map1', { connected: false }),
    );
    expect(repeatedBreak).toBe(trajectory);

    trajectory = appendTrajectoryObservation(trajectory, 'UAV-001', observedState(4, 'map1'));
    expect(trajectory.devices['UAV-001']?.points.at(-1)?.segment).toBe(3);

    const geoState: DeviceState = {
      ...observedState(5),
      pose: {
        position: { geo: { latitude: 31, longitude: 121, altitude: 0 } },
      },
    };
    trajectory = appendTrajectoryObservation(trajectory, 'UAV-001', geoState);
    expect(trajectory.devices['UAV-001']?.last).toBeNull();
    expect(trajectory.devices['UAV-001']?.segment).toBe(4);

    const invalidTimestamp: DeviceState = {
      ...observedState(6),
      observed_at: 'not-a-time',
    };
    trajectory = appendTrajectoryObservation(trajectory, 'UAV-001', observedState(6));
    const beforeInvalid = trajectory;
    expect(appendTrajectoryObservation(trajectory, 'UAV-001', invalidTimestamp)).toBe(
      beforeInvalid,
    );
  });

  it('handles missing states and unknown device breaks without inventing segments', () => {
    const empty = createTrajectoryState();
    expect(breakTrajectory(empty, 'missing')).toBe(empty);
    expect(appendTrajectoryObservation(empty, 'missing', null)).toBe(empty);
  });
});
