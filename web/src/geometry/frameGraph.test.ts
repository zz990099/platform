import { describe, expect, it } from 'vitest';

import type { FramesResponse, LocalPosition, Pose, Vector3 } from '../api/types';
import {
  geometryFixtures,
  quaternionFromPitchDegrees,
  quaternionFromYawDegrees,
} from '../test/geometryFixtures';
import {
  FrameConfigError,
  FrameGraph,
  FrameIdError,
  IDENTITY_TRANSFORM,
  rotateVector,
  tryNormalizeQuaternion,
} from './frameGraph';
import { normalizeDegrees } from './scene';

const IDENTITY_QUATERNION = { x: 0, y: 0, z: 0, w: 1 };

function cloneResponse(response: FramesResponse): FramesResponse {
  return JSON.parse(JSON.stringify(response)) as FramesResponse;
}

function extendedResponse(): FramesResponse {
  const response = cloneResponse(geometryFixtures.base_gateway);
  const dock = geometryFixtures.extended_config.transforms[1];
  if (dock === undefined) {
    throw new Error('dock fixture missing');
  }
  response.transforms.push({
    parent: dock.parent,
    child: dock.child,
    translation: dock.translation,
    rotation: IDENTITY_QUATERNION,
  });
  return response;
}

function tiltedResponse(): FramesResponse {
  const edge = geometryFixtures.tilted_config.transforms[0];
  if (edge === undefined) {
    throw new Error('tilted fixture missing');
  }
  return {
    default_frame: geometryFixtures.tilted_config.default_frame,
    transforms: [
      {
        parent: edge.parent,
        child: edge.child,
        translation: edge.translation,
        rotation: quaternionFromPitchDegrees(30),
      },
    ],
  };
}

function pitch90Response(): FramesResponse {
  const edge = geometryFixtures.pitch_90_config.transforms[0];
  if (edge === undefined) {
    throw new Error('pitch 90 fixture missing');
  }
  return {
    default_frame: geometryFixtures.pitch_90_config.default_frame,
    transforms: [
      {
        parent: edge.parent,
        child: edge.child,
        translation: edge.translation,
        rotation: quaternionFromPitchDegrees(90),
      },
    ],
  };
}

function expectVector(actual: Vector3 | undefined, expected: Vector3): void {
  expect(actual).toBeDefined();
  if (actual === undefined) {
    return;
  }
  expect(actual.x).toBeCloseTo(expected.x, 6);
  expect(actual.y).toBeCloseTo(expected.y, 6);
  expect(actual.z).toBeCloseTo(expected.z, 6);
}

function poseForDevice(device: (typeof geometryFixtures.devices)[number]): Pose {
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

describe('FrameGraph static transforms', () => {
  it('implements identity, unreachable, and reversed transform rules', () => {
    const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    expect(graph.defaultFrame).toBe('map1');
    expect(graph.knownFrames).toEqual(['map1', 'map2']);
    expect(graph.lookupTransform('map3', 'map3')).toEqual(IDENTITY_TRANSFORM);
    expect(graph.canTransform('map3', 'map1')).toBe(false);
    expect(graph.lookupTransform('map3', 'map1')).toBeUndefined();
    expect(graph.lookupTransform('map2', 'map1')).toBeDefined();
    expect(graph.lookupTransform('map1', 'map2')).toBeDefined();
    expect(() => graph.lookupTransform('', 'map1')).toThrow(FrameIdError);
    expect(() => graph.lookupTransform(' map1', 'map1')).toThrow(FrameIdError);
  });

  it('transforms position forward, backward, and through multi-level composition', () => {
    const base = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    const source: LocalPosition = {
      frame_id: 'map2',
      x: 10,
      y: 5,
      z: 0,
    };
    const inMap1 = base.transformPosition(source, 'map1');
    expectVector(inMap1, { x: 95, y: 30, z: 5 });
    expectVector(base.transformPosition(inMap1 ?? source, 'map2'), {
      x: 10,
      y: 5,
      z: 0,
    });
    expect(source).toEqual({ frame_id: 'map2', x: 10, y: 5, z: 0 });

    const extended = FrameGraph.fromGateway(extendedResponse());
    const dockOrigin: LocalPosition = { frame_id: 'dock', x: 0, y: 0, z: 0 };
    const dockInMap1 = extended.transformPosition(dockOrigin, 'map1');
    expectVector(dockInMap1, geometryFixtures.dock_origin_in_map1);
    expectVector(extended.transformPosition(dockInMap1 ?? dockOrigin, 'dock'), {
      x: 0,
      y: 0,
      z: 0,
    });
  });

  it('matches all shared device position and yaw vectors without mutating inputs', () => {
    const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    for (const device of geometryFixtures.devices) {
      const pose = poseForDevice(device);
      const snapshot = JSON.stringify(pose);
      for (const [target, expected] of Object.entries(device.expected)) {
        const transformed = graph.transformPose(pose, target);
        if (expected === null) {
          expect(transformed).toBeUndefined();
          continue;
        }
        expect(transformed).toBeDefined();
        const local = transformed?.position.local;
        expect(local?.frame_id).toBe(target);
        expectVector(local, expected);
        const orientation = transformed?.orientation;
        if (orientation === undefined) {
          throw new Error('expected orientation is missing');
        }
        const forward = rotateVector(orientation, { x: 1, y: 0, z: 0 });
        const yaw = normalizeDegrees((Math.atan2(forward.y, forward.x) * 180) / Math.PI);
        expect(normalizeDegrees(yaw - expected.yaw_deg)).toBeCloseTo(0, 6);
      }
      expect(JSON.stringify(pose)).toBe(snapshot);
    }
  });

  it('preserves 3D height for tilted transforms and reverses exactly', () => {
    const graph = FrameGraph.fromGateway(tiltedResponse());
    const fixture = geometryFixtures.tilted_point;
    const input: LocalPosition = {
      frame_id: fixture.source_frame,
      ...fixture.input,
    };
    const transformed = graph.transformPosition(input, fixture.target_frame);
    expectVector(transformed, fixture.expected);
    expectVector(
      graph.transformPosition(transformed ?? input, fixture.source_frame),
      fixture.input,
    );
    expect(input).toEqual({ frame_id: fixture.source_frame, ...fixture.input });
  });

  it('handles vertical forward, missing orientation, invalid orientation, and q/-q', () => {
    const verticalGraph = FrameGraph.fromGateway(pitch90Response());
    const verticalPose: Pose = {
      position: { local: { frame_id: 'vertical', x: 0, y: 0, z: 0 } },
      orientation: quaternionFromYawDegrees(0),
    };
    const vertical = verticalGraph.transformPose(verticalPose, 'parent');
    expect(vertical?.orientation).toBeDefined();
    const forward = rotateVector(vertical?.orientation ?? verticalPose.orientation!, {
      x: 1,
      y: 0,
      z: 0,
    });
    expect(Math.hypot(forward.x, forward.y)).toBeLessThan(1e-6);

    const base = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    const missingOrientation = base.transformPose(
      { position: { local: { frame_id: 'map2', x: 10, y: 5, z: 0 } } },
      'map1',
    );
    expect(missingOrientation?.position.local).toMatchObject({ frame_id: 'map1', x: 95, y: 30 });
    expect(missingOrientation?.orientation).toBeUndefined();
    expect(missingOrientation?.orientation_error).toBeUndefined();

    const invalidOrientation = base.transformPose(
      {
        position: { local: { frame_id: 'map2', x: 10, y: 5, z: 0 } },
        orientation: { x: 0, y: 0, z: 0, w: 0 },
      },
      'map1',
    );
    expect(invalidOrientation?.position.local).toMatchObject({ frame_id: 'map1', x: 95, y: 30 });
    expect(invalidOrientation?.orientation).toBeUndefined();
    expect(invalidOrientation?.orientation_error?.code).toBe('INVALID_ORIENTATION');

    const positive = base.transformPose({ ...poseForDevice(geometryFixtures.devices[1]!) }, 'map1');
    const negatedSource = poseForDevice(geometryFixtures.devices[1]!);
    if (negatedSource.orientation !== undefined) {
      negatedSource.orientation = {
        x: -negatedSource.orientation.x,
        y: -negatedSource.orientation.y,
        z: -negatedSource.orientation.z,
        w: -negatedSource.orientation.w,
      };
    }
    const negated = base.transformPose(negatedSource, 'map1');
    expect(negated?.orientation).toEqual(positive?.orientation);
    expect(tryNormalizeQuaternion({ x: 0, y: 0, z: 0, w: Number.NaN })).toBeNull();
    expect(tryNormalizeQuaternion({ x: 0, y: 0, z: 0, w: 1.01 })).toBeNull();
  });

  it('preserves an existing orientation diagnostic and rejects geo transform', () => {
    const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    const transformed = graph.transformPose(
      {
        position: { local: { frame_id: 'map2', x: 0, y: 0, z: 0 } },
        orientation_error: { code: 'SOURCE_ERROR', message: 'source diagnostic' },
      },
      'map1',
    );
    expect(transformed?.orientation_error?.code).toBe('SOURCE_ERROR');
    expect(
      graph.transformPose(
        {
          position: { geo: { latitude: 31, longitude: 121, altitude: 0 } },
        },
        'map1',
      ),
    ).toBeUndefined();
  });

  it('rejects nonfinite coordinates and malformed frame graphs', () => {
    const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
    expect(() =>
      graph.transformPosition({ frame_id: 'map2', x: Number.NaN, y: 0, z: 0 }, 'map1'),
    ).toThrow(FrameConfigError);

    const baseTransform = cloneResponse(geometryFixtures.base_gateway).transforms[0]!;
    const invalidResponses: FramesResponse[] = [
      { default_frame: 'map1', transforms: [{ ...baseTransform, child: 'map1' }] },
      {
        default_frame: 'map1',
        transforms: [baseTransform, { ...baseTransform }],
      },
      {
        default_frame: 'map1',
        transforms: [baseTransform, { ...baseTransform, parent: 'other' }],
      },
      {
        default_frame: 'map1',
        transforms: [baseTransform, { ...baseTransform, parent: 'map2', child: 'map1' }],
      },
      {
        default_frame: '',
        transforms: [],
      },
      {
        default_frame: 'map1',
        transforms: [{ ...baseTransform, child: ' map2' }],
      },
      {
        default_frame: 'map1',
        transforms: [
          {
            ...baseTransform,
            translation: { ...baseTransform.translation, x: Number.POSITIVE_INFINITY },
          },
        ],
      },
      {
        default_frame: 'map1',
        transforms: [
          {
            ...baseTransform,
            rotation: { x: 0, y: 0, z: 0, w: 0 },
          },
        ],
      },
      {
        default_frame: 'map1',
        transforms: [
          {
            ...baseTransform,
            rotation: { x: 0, y: 0, z: 0, w: 1.01 },
          },
        ],
      },
    ];
    for (const response of invalidResponses) {
      expect(() => FrameGraph.fromGateway(response)).toThrow(FrameConfigError);
    }

    const emptyGraph = FrameGraph.fromGateway({ default_frame: 'map1', transforms: [] });
    expect(emptyGraph.canTransform('map1', 'map1')).toBe(true);
    expect(emptyGraph.canTransform('map1', 'map2')).toBe(false);
  });
});
