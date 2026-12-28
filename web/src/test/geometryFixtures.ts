import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import type { FramesResponse, Quaternion, Vector3 } from '../api/types';

export interface GeometryDeviceFixture {
  device_id: string;
  source_frame: string;
  position: Vector3;
  yaw_deg: number;
  expected: Record<string, { x: number; y: number; z: number; yaw_deg: number } | null>;
}

interface GeometryFixtureDocument {
  base_gateway: FramesResponse;
  extended_config: {
    default_frame: string;
    transforms: Array<{ parent: string; child: string; translation: Vector3 }>;
  };
  tilted_config: {
    default_frame: string;
    transforms: Array<{ parent: string; child: string; translation: Vector3 }>;
  };
  pitch_90_config: {
    default_frame: string;
    transforms: Array<{ parent: string; child: string; translation: Vector3 }>;
  };
  devices: GeometryDeviceFixture[];
  tilted_point: {
    source_frame: string;
    target_frame: string;
    input: Vector3;
    expected: Vector3;
  };
  dock_origin_in_map1: Vector3;
}

const fixturePath = resolve(
  dirname(fileURLToPath(import.meta.url)),
  '../../../tests/fixtures/geometry/transforms.json',
);

export const geometryFixtures = JSON.parse(
  readFileSync(fixturePath, 'utf8'),
) as GeometryFixtureDocument;

export function quaternionFromYawDegrees(yawDegrees: number): Quaternion {
  const half = (yawDegrees * Math.PI) / 360;
  return { x: 0, y: 0, z: Math.sin(half), w: Math.cos(half) };
}

export function quaternionFromPitchDegrees(pitchDegrees: number): Quaternion {
  const half = (pitchDegrees * Math.PI) / 360;
  return { x: 0, y: Math.sin(half), z: 0, w: Math.cos(half) };
}

function cloneFrames(response: FramesResponse): FramesResponse {
  return JSON.parse(JSON.stringify(response)) as FramesResponse;
}

export function framesResponseWithDock(): FramesResponse {
  const response = cloneFrames(geometryFixtures.base_gateway);
  const dock = geometryFixtures.extended_config.transforms[1];
  if (dock === undefined) {
    throw new Error('dock fixture missing');
  }
  response.transforms.push({
    parent: dock.parent,
    child: dock.child,
    translation: dock.translation,
    rotation: { x: 0, y: 0, z: 0, w: 1 },
  });
  return response;
}

export function tiltedFramesResponse(): FramesResponse {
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

export function pitch90FramesResponse(): FramesResponse {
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
