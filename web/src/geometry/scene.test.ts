import { describe, expect, it } from 'vitest';

import type { DeviceState, JsonObject, Pose } from '../api/types';
import type { DeviceRecord } from '../state/deviceMerge';
import type { TaskRecord } from '../state/taskMerge';
import {
  appendTrajectoryObservation,
  createTrajectoryState,
  type TrajectoryPoint,
} from '../state/trajectory';
import { finishedTaskFixture, makeDeviceState } from '../test/fixtures';
import {
  framesResponseWithDock,
  geometryFixtures,
  pitch90FramesResponse,
  quaternionFromYawDegrees,
  type GeometryDeviceFixture,
} from '../test/geometryFixtures';
import { FrameGraph } from './frameGraph';
import {
  candidateFrames,
  draftInvalidationMessage,
  evaluateTargetBinding,
  extractTaskTarget,
  normalizeDegrees,
  projectDevice,
  projectDevicesForScene,
  projectTrajectories,
  projectTrajectoryPoints,
  resolveDeviceClick,
  type DraftInvalidationCode,
} from './scene';
import { createViewport, scaleBarForViewport, worldToScreen } from './viewport';

function poseForFixture(device: GeometryDeviceFixture): Pose {
  return {
    position: {
      local: {
        frame_id: device.source_frame,
        x: device.position.x,
        y: device.position.y,
        z: device.position.z,
      },
    },
    orientation: quaternionFromYawDegrees(device.yaw_deg),
  };
}

function deviceRecord(
  device: GeometryDeviceFixture,
  overrides: Partial<DeviceRecord> = {},
): DeviceRecord {
  const state: DeviceState = {
    device_id: device.device_id,
    connected: true,
    observed_at: '2026-12-26T10:00:00Z',
    pose: poseForFixture(device),
  };
  return {
    device_id: device.device_id,
    description: {
      device_id: device.device_id,
      name: device.device_id,
      device_type: 'mock',
      adapter_name: 'mock',
      supported_actions: ['navigation/navigate'],
      supported_services: [],
      supported_events: [],
    },
    state,
    lastKnownPose: state.pose ?? null,
    stateError: null,
    stateStale: false,
    resource: { status: 'FREE' },
    resourceError: null,
    resourceStale: false,
    frameConflict: false,
    needsCatalogRefresh: false,
    needsStateRequery: false,
    ...overrides,
  };
}

function allDeviceRecords(): DeviceRecord[] {
  return geometryFixtures.devices.map((device) => deviceRecord(device));
}

function makeTaskRecord(params: JsonObject | null): TaskRecord {
  return {
    summary: finishedTaskFixture.summary,
    params,
    paramsError: null,
    result: null,
    resultError: null,
    detailRevision: finishedTaskFixture.summary.revision,
    detailStale: false,
  };
}

function trajectoryPoint(
  frameId: string,
  x: number,
  y: number,
  z: number,
  segment: number,
): TrajectoryPoint {
  return {
    frame_id: frameId,
    x,
    y,
    z,
    observed_at: '2026-12-26T10:00:00Z',
    segment,
  };
}

describe('scene device and view projection', () => {
  it('matches all shared three-device visibility, position, and yaw vectors', () => {
    const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    const records = allDeviceRecords();
    for (const device of geometryFixtures.devices) {
      const record = records.find((entry) => entry.device_id === device.device_id);
      if (record === undefined) {
        throw new Error(`missing record for ${device.device_id}`);
      }
      for (const [viewFrame, expected] of Object.entries(device.expected)) {
        const projection = projectDevice(record, graph, viewFrame);
        if (expected === null) {
          expect(projection.visible).toBe(false);
          expect(projection.reason).toBe('UNREACHABLE');
          continue;
        }
        expect(projection.visible).toBe(true);
        expect(projection.reason).toBe('VISIBLE');
        expect(projection.displayedPosition?.frame_id).toBe(viewFrame);
        expect(projection.displayedPosition?.x).toBeCloseTo(expected.x, 6);
        expect(projection.displayedPosition?.y).toBeCloseTo(expected.y, 6);
        expect(projection.displayedPosition?.z).toBeCloseTo(expected.z, 6);
        expect(projection.yawDeg).toBeCloseTo(expected.yaw_deg, 6);
      }
    }

    const robot = records[0];
    const uav = records[1];
    if (robot === undefined || uav === undefined) {
      throw new Error('device fixtures missing');
    }
    expect(projectDevice(robot, graph, 'map2').screenYawDeg).toBeCloseTo(90, 6);
    expect(projectDevice(uav, graph, 'map1').screenYawDeg).toBeCloseTo(-90, 6);
  });

  it('hides arrows for vertical forward, missing, or invalid orientation without losing position', () => {
    const baseGraph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    const uav = geometryFixtures.devices[1];
    if (uav === undefined) {
      throw new Error('UAV fixture missing');
    }
    const missingOrientation = deviceRecord(uav);
    if (missingOrientation.state?.pose !== undefined) {
      delete missingOrientation.state.pose.orientation;
    }
    const missingProjection = projectDevice(missingOrientation, baseGraph, 'map1');
    expect(missingProjection.visible).toBe(true);
    expect(missingProjection.arrowHidden).toBe(true);
    expect(missingProjection.yawDeg).toBeNull();

    const invalidOrientation = deviceRecord(uav);
    if (invalidOrientation.state?.pose !== undefined) {
      invalidOrientation.state.pose.orientation = { x: 0, y: 0, z: 0, w: 0 };
    }
    const invalidProjection = projectDevice(invalidOrientation, baseGraph, 'map1');
    expect(invalidProjection.visible).toBe(true);
    expect(invalidProjection.arrowHidden).toBe(true);

    const verticalGraph = FrameGraph.fromGateway(pitch90FramesResponse());
    const verticalRecord: DeviceRecord = deviceRecord(
      {
        device_id: 'VERTICAL-001',
        source_frame: 'vertical',
        position: { x: 0, y: 0, z: 0 },
        yaw_deg: 0,
        expected: {},
      },
      {
        description: null,
      },
    );
    const verticalProjection = projectDevice(verticalRecord, verticalGraph, 'parent');
    expect(verticalProjection.visible).toBe(true);
    expect(verticalProjection.arrowHidden).toBe(true);

    const noPose = deviceRecord(uav, { state: null });
    expect(projectDevice(noPose, baseGraph, 'map1')).toMatchObject({
      visible: false,
      reason: 'NO_LOCAL_POSE',
    });
    const geo = deviceRecord(uav);
    if (geo.state !== null) {
      geo.state.pose = {
        position: { geo: { latitude: 31, longitude: 121, altitude: 0 } },
      };
    }
    expect(projectDevice(geo, baseGraph, 'map1').reason).toBe('NO_LOCAL_POSE');
    expect(projectDevice(deviceRecord(uav), null, 'map1').reason).toBe('UNREACHABLE');
    expect(projectDevice(deviceRecord(uav), baseGraph, null).reason).toBe('UNREACHABLE');
  });

  it('projects device screen positions with the viewport mapping', () => {
    const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    const viewport = createViewport(50, 20, 4);
    const scene = projectDevicesForScene(allDeviceRecords(), graph, 'map1', viewport, 960, 540);
    const uav = scene.find((entry) => entry.projection.deviceId === 'UAV-001');
    expect(uav?.screen).toEqual(worldToScreen({ x: 95, y: 30 }, viewport, 960, 540));
    const dog = scene.find((entry) => entry.projection.deviceId === 'DOG-001');
    expect(dog?.screen).toBeNull();
  });

  it('keeps visible devices in the current frame and switches to source for unreachable ones', () => {
    const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    const records = allDeviceRecords();
    const robot = records[0];
    const dog = records[2];
    if (robot === undefined || dog === undefined) {
      throw new Error('fixtures missing');
    }
    expect(resolveDeviceClick(robot, graph, 'map1')).toEqual({
      kind: 'stay',
      deviceId: 'ROBOT-001',
    });
    expect(resolveDeviceClick(dog, graph, 'map1')).toEqual({
      kind: 'switch-and-focus',
      deviceId: 'DOG-001',
      frameId: 'map3',
      position: { x: 20, y: 30 },
    });
    expect(
      resolveDeviceClick(
        deviceRecord(geometryFixtures.devices[0]!, { state: null }),
        graph,
        'map1',
      ),
    ).toEqual({
      kind: 'details-only',
      deviceId: 'ROBOT-001',
    });
    expect(resolveDeviceClick(robot, null, 'map1').kind).toBe('stay');
  });
});

describe('candidate frames, targets, and trajectory projection', () => {
  it('builds deduplicated frame candidates from config, devices, tasks, and current selection', () => {
    const graph = FrameGraph.fromGateway(framesResponseWithDock());
    const task = makeTaskRecord({
      target: {
        local: {
          frame_id: 'ship',
          x: 1,
          y: 2,
          z: 0,
        },
      },
    });
    expect(candidateFrames(graph, allDeviceRecords(), [task], 'custom')).toEqual([
      'map1',
      'map2',
      'dock',
      'map3',
      'ship',
      'custom',
    ]);
    expect(candidateFrames(null, [], [], null)).toEqual([]);
    expect(candidateFrames(graph, allDeviceRecords(), [task], ' map1')).not.toContain(' map1');
  });

  it('extracts only explicit finite local targets from task params', () => {
    const valid = makeTaskRecord({
      target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
    });
    expect(extractTaskTarget(valid)).toEqual({
      frame_id: 'map2',
      x: 20,
      y: 35,
      z: 0,
    });
    expect(extractTaskTarget(makeTaskRecord(null))).toBeNull();
    expect(
      extractTaskTarget(makeTaskRecord({ target: { local: { frame_id: 'map2' } } })),
    ).toBeNull();
    expect(
      extractTaskTarget(
        makeTaskRecord({
          target: { geo: { latitude: 31, longitude: 121, altitude: 0 } },
        }),
      ),
    ).toBeNull();
    expect(
      extractTaskTarget(
        makeTaskRecord({ target: { local: { frame_id: 'map2', x: 'bad', y: 0, z: 0 } } }),
      ),
    ).toBeNull();
  });

  it('projects 101 observations to the latest 100 points and preserves source height', () => {
    let trajectory = createTrajectoryState();
    for (let index = 0; index < 101; index += 1) {
      trajectory = appendTrajectoryObservation(
        trajectory,
        'UAV-001',
        makeDeviceState({
          device_id: 'UAV-001',
          observed_at: new Date(Date.UTC(2026, 11, 26, 10, 0, 0) + index * 1_000).toISOString(),
          pose: {
            position: {
              local: {
                frame_id: 'map2',
                x: index,
                y: index + 1,
                z: index * 0.25,
              },
            },
            orientation: { x: 0, y: 0, z: 0, w: 1 },
          },
        }),
      );
    }
    const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    const viewport = createViewport(50, 20, 2);
    const projected = projectTrajectories(trajectory, graph, 'map1', viewport, 960, 540);
    expect(projected).toHaveLength(1);
    expect(projected[0]?.screenPoints).toHaveLength(100);
    expect(projected[0]?.sourcePoints).toHaveLength(100);
    expect(projected[0]?.sourcePoints[0]?.z).toBe(0.25);
    expect(projected[0]?.sourcePoints.at(-1)?.z).toBe(25);
    expect(projected[0]?.sourcePoints.every((point) => point.frame_id === 'map2')).toBe(true);

    const expectedFirst = graph.transformPosition(
      {
        frame_id: projected[0]?.sourcePoints[0]?.frame_id ?? 'map2',
        x: projected[0]?.sourcePoints[0]?.x ?? 0,
        y: projected[0]?.sourcePoints[0]?.y ?? 0,
        z: projected[0]?.sourcePoints[0]?.z ?? 0,
      },
      'map1',
    );
    if (expectedFirst !== undefined) {
      expect(projected[0]?.screenPoints[0]).toEqual(
        worldToScreen({ x: expectedFirst.x, y: expectedFirst.y }, viewport, 960, 540),
      );
    }
  });

  it('breaks projected lines at unreachable points and segment changes', () => {
    const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    const viewport = createViewport();
    const points: TrajectoryPoint[] = [
      trajectoryPoint('map2', 0, 0, 1, 1),
      trajectoryPoint('map3', 1, 1, 2, 1),
      trajectoryPoint('map2', 2, 2, 3, 1),
      trajectoryPoint('map2', 3, 3, 4, 2),
    ];
    const segments = projectTrajectoryPoints('UAV-001', points, graph, 'map1', viewport, 960, 540);
    expect(segments.map((segment) => segment.sourcePoints)).toEqual([
      [points[0]],
      [points[2]],
      [points[3]],
    ]);
    expect(segments.map((segment) => segment.sourcePoints[0]?.z)).toEqual([1, 3, 4]);

    const noGraph = projectTrajectoryPoints('UAV-001', points, null, 'map1', viewport, 960, 540);
    expect(noGraph).toEqual([]);
  });
});

describe('target binding validation', () => {
  const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
  const uavFixture = geometryFixtures.devices[1];
  if (uavFixture === undefined) {
    throw new Error('UAV fixture missing');
  }
  const baseRecord = deviceRecord(uavFixture);
  const baseInput = {
    deviceId: 'UAV-001',
    frameId: 'map2',
    selectedDeviceId: 'UAV-001',
    currentFrame: 'map2',
    connectionStatus: 'synced' as const,
    record: baseRecord,
  };

  it('accepts fresh synced binding and preserves it while the device moves in-frame', () => {
    expect(evaluateTargetBinding(baseInput)).toEqual({ valid: true });
    const moved = deviceRecord(uavFixture);
    if (moved.state?.pose?.position.local !== undefined) {
      moved.state.pose.position.local.x = 42;
      moved.state.pose.position.local.y = 21;
    }
    expect(evaluateTargetBinding({ ...baseInput, record: moved })).toEqual({ valid: true });
  });

  it('rejects every invalidation condition with an explicit reason', () => {
    const cases: Array<[Parameters<typeof evaluateTargetBinding>[0], DraftInvalidationCode]> = [
      [{ ...baseInput, connectionStatus: 'unsynced' }, 'CONNECTION_UNSYNCED'],
      [{ ...baseInput, selectedDeviceId: 'ROBOT-001' }, 'DEVICE_CHANGED'],
      [{ ...baseInput, currentFrame: 'map1' }, 'VIEW_CHANGED'],
      [{ ...baseInput, record: undefined }, 'DEVICE_CHANGED'],
      [
        {
          ...baseInput,
          record: deviceRecord(uavFixture, {
            stateError: { code: 'BAD', message: 'bad' },
          }),
        },
        'STATE_INVALID',
      ],
      [{ ...baseInput, record: deviceRecord(uavFixture, { stateStale: true }) }, 'STATE_INVALID'],
      [
        { ...baseInput, record: deviceRecord(uavFixture, { frameConflict: true }) },
        'STATE_INVALID',
      ],
      [
        { ...baseInput, record: deviceRecord(uavFixture, { needsStateRequery: true }) },
        'STATE_INVALID',
      ],
      [{ ...baseInput, record: deviceRecord(uavFixture, { state: null }) }, 'DEVICE_OFFLINE'],
      [
        {
          ...baseInput,
          record: deviceRecord(uavFixture, {
            state: {
              device_id: 'UAV-001',
              connected: false,
              pose: poseForFixture(uavFixture),
            },
          }),
        },
        'DEVICE_OFFLINE',
      ],
      [
        {
          ...baseInput,
          record: deviceRecord(uavFixture, {
            state: { device_id: 'UAV-001', connected: true },
          }),
        },
        'LOCATION_MISSING',
      ],
      [
        {
          ...baseInput,
          record: deviceRecord(uavFixture, {
            state: {
              device_id: 'UAV-001',
              connected: true,
              pose: {
                position: { local: { frame_id: 'map1', x: 0, y: 0, z: 0 } },
              },
            },
          }),
        },
        'FRAME_CHANGED',
      ],
    ];
    for (const [input, reason] of cases) {
      expect(evaluateTargetBinding(input)).toEqual({ valid: false, reason });
    }
    expect(graph.canTransform('map2', 'map2')).toBe(true);
  });

  it('normalizes degrees, computes scale bars, and labels all draft invalidations', () => {
    expect(normalizeDegrees(190)).toBe(-170);
    expect(normalizeDegrees(-190)).toBe(170);
    expect(scaleBarForViewport(createViewport(0, 0, 8), 100).pixels).toBeCloseTo(80, 9);
    const codes: DraftInvalidationCode[] = [
      'VIEW_CHANGED',
      'DEVICE_CHANGED',
      'CONNECTION_UNSYNCED',
      'DEVICE_OFFLINE',
      'LOCATION_MISSING',
      'FRAME_CHANGED',
      'STATE_INVALID',
      'CANCELLED',
      'ACCEPTED',
    ];
    for (const code of codes) {
      expect(draftInvalidationMessage(code)).not.toBe('');
    }
  });
});
