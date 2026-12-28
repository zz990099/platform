import type {
  ErrorDetail,
  FramesResponse,
  LocalPosition,
  Pose,
  Quaternion,
  Vector3,
} from '../api/types';

const UNIT_QUATERNION_TOLERANCE = 1e-6;

export interface RigidTransform {
  readonly rotation: Quaternion;
  readonly translation: Vector3;
}

export class FrameConfigError extends Error {
  public constructor(message: string) {
    super(message);
    this.name = 'FrameConfigError';
  }
}

export class FrameIdError extends Error {
  public constructor(message: string) {
    super(message);
    this.name = 'FrameIdError';
  }
}

function assertFinite(value: number, label: string): void {
  if (!Number.isFinite(value)) {
    throw new FrameConfigError(`${label} must be finite`);
  }
}

function assertFiniteVector(vector: Vector3, label: string): void {
  assertFinite(vector.x, `${label}.x`);
  assertFinite(vector.y, `${label}.y`);
  assertFinite(vector.z, `${label}.z`);
}

export function isValidFrameId(frameId: string): boolean {
  return frameId.length > 0 && frameId.trim() === frameId;
}

function assertFrameId(frameId: string, label: string): void {
  if (!isValidFrameId(frameId)) {
    throw new FrameConfigError(`${label} must be a non-empty frame ID without edge whitespace`);
  }
}

function assertTransformFrameId(frameId: string, label: string): void {
  if (!isValidFrameId(frameId)) {
    throw new FrameIdError(`${label} must be a non-empty frame ID without edge whitespace`);
  }
}

function quaternionNorm(rotation: Quaternion): number {
  return Math.hypot(rotation.x, rotation.y, rotation.z, rotation.w);
}

function normalizeQuaternion(rotation: Quaternion, label: string): Quaternion {
  const components = [rotation.x, rotation.y, rotation.z, rotation.w];
  if (components.some((value) => !Number.isFinite(value))) {
    throw new FrameConfigError(`${label} must contain only finite numbers`);
  }
  const norm = quaternionNorm(rotation);
  if (norm === 0 || Math.abs(norm - 1) > UNIT_QUATERNION_TOLERANCE) {
    throw new FrameConfigError(`${label} must be a unit quaternion within 1e-6`);
  }
  const normalized = {
    x: rotation.x / norm,
    y: rotation.y / norm,
    z: rotation.z / norm,
    w: rotation.w / norm,
  };
  if (normalized.w < 0) {
    return {
      x: -normalized.x,
      y: -normalized.y,
      z: -normalized.z,
      w: -normalized.w,
    };
  }
  return normalized;
}

export function tryNormalizeQuaternion(rotation: Quaternion): Quaternion | null {
  try {
    return normalizeQuaternion(rotation, 'quaternion');
  } catch {
    return null;
  }
}

export const IDENTITY_QUATERNION: Quaternion = { x: 0, y: 0, z: 0, w: 1 };
export const IDENTITY_TRANSFORM: RigidTransform = {
  rotation: IDENTITY_QUATERNION,
  translation: { x: 0, y: 0, z: 0 },
};

function multiplyQuaternions(left: Quaternion, right: Quaternion): Quaternion {
  return normalizeQuaternion(
    {
      x: left.w * right.x + left.x * right.w + left.y * right.z - left.z * right.y,
      y: left.w * right.y - left.x * right.z + left.y * right.w + left.z * right.x,
      z: left.w * right.z + left.x * right.y - left.y * right.x + left.z * right.w,
      w: left.w * right.w - left.x * right.x - left.y * right.y - left.z * right.z,
    },
    'composed rotation',
  );
}

function conjugate(rotation: Quaternion): Quaternion {
  return normalizeQuaternion(
    { x: -rotation.x, y: -rotation.y, z: -rotation.z, w: rotation.w },
    'inverse rotation',
  );
}

function cross(left: Vector3, right: Vector3): Vector3 {
  return {
    x: left.y * right.z - left.z * right.y,
    y: left.z * right.x - left.x * right.z,
    z: left.x * right.y - left.y * right.x,
  };
}

export function rotateVector(rotation: Quaternion, vector: Vector3): Vector3 {
  const normalized = normalizeQuaternion(rotation, 'rotation');
  const q = { x: normalized.x, y: normalized.y, z: normalized.z };
  const doubledCross = cross(q, vector);
  const t = {
    x: doubledCross.x * 2,
    y: doubledCross.y * 2,
    z: doubledCross.z * 2,
  };
  const qCrossT = cross(q, t);
  return {
    x: vector.x + normalized.w * t.x + qCrossT.x,
    y: vector.y + normalized.w * t.y + qCrossT.y,
    z: vector.z + normalized.w * t.z + qCrossT.z,
  };
}

export function composeTransforms(left: RigidTransform, right: RigidTransform): RigidTransform {
  const rotatedTranslation = rotateVector(left.rotation, right.translation);
  return {
    rotation: multiplyQuaternions(left.rotation, right.rotation),
    translation: {
      x: rotatedTranslation.x + left.translation.x,
      y: rotatedTranslation.y + left.translation.y,
      z: rotatedTranslation.z + left.translation.z,
    },
  };
}

export function invertTransform(transform: RigidTransform): RigidTransform {
  const inverseRotation = conjugate(transform.rotation);
  const inverseTranslation = rotateVector(inverseRotation, transform.translation);
  return {
    rotation: inverseRotation,
    translation: {
      x: -inverseTranslation.x,
      y: -inverseTranslation.y,
      z: -inverseTranslation.z,
    },
  };
}

function transformKey(parent: string, child: string): string {
  return `${parent}\u0000${child}`;
}

interface ChildEdge {
  child: string;
  transform: RigidTransform;
}

export class FrameGraph {
  private readonly roots = new Map<string, string>();
  private readonly rootTransforms = new Map<string, RigidTransform>();
  private readonly orderedFrames: string[];
  public readonly defaultFrame: string;

  private constructor(defaultFrame: string, orderedFrames: string[]) {
    this.defaultFrame = defaultFrame;
    this.orderedFrames = orderedFrames;
  }

  public static fromGateway(response: FramesResponse): FrameGraph {
    assertFrameId(response.default_frame, 'default_frame');
    const nodes = new Set<string>([response.default_frame]);
    const parentByChild = new Map<string, string>();
    const childrenByParent = new Map<string, ChildEdge[]>();
    const seenEdges = new Set<string>();
    const orderedFrames = [response.default_frame];

    for (const [index, edge] of response.transforms.entries()) {
      const parent = edge.parent;
      const child = edge.child;
      assertFrameId(parent, `transforms[${index}].parent`);
      assertFrameId(child, `transforms[${index}].child`);
      if (parent === child) {
        throw new FrameConfigError(`transforms[${index}] cannot be a self edge`);
      }
      const key = transformKey(parent, child);
      if (seenEdges.has(key)) {
        throw new FrameConfigError(`duplicate frame edge ${parent} -> ${child}`);
      }
      seenEdges.add(key);
      const existingParent = parentByChild.get(child);
      if (existingParent !== undefined) {
        throw new FrameConfigError(
          `frame ${child} has multiple parents: ${existingParent} and ${parent}`,
        );
      }
      parentByChild.set(child, parent);
      assertFiniteVector(edge.translation, `transforms[${index}].translation`);
      const rotation = normalizeQuaternion(edge.rotation, `transforms[${index}].rotation`);
      const transform: RigidTransform = {
        rotation,
        translation: edge.translation,
      };
      const children = childrenByParent.get(parent) ?? [];
      children.push({ child, transform });
      childrenByParent.set(parent, children);
      nodes.add(parent);
      nodes.add(child);
      if (!orderedFrames.includes(parent)) {
        orderedFrames.push(parent);
      }
      if (!orderedFrames.includes(child)) {
        orderedFrames.push(child);
      }
    }

    const graph = new FrameGraph(response.default_frame, orderedFrames);
    const roots = [...nodes].filter((frame) => !parentByChild.has(frame));
    if (roots.length === 0) {
      throw new FrameConfigError('frame graph contains a cycle');
    }

    const visited = new Set<string>();
    for (const root of roots) {
      graph.roots.set(root, root);
      graph.rootTransforms.set(root, IDENTITY_TRANSFORM);
      const stack = [root];
      while (stack.length > 0) {
        const parent = stack.pop();
        if (parent === undefined) {
          break;
        }
        const parentTransform = graph.rootTransforms.get(parent);
        if (parentTransform === undefined) {
          throw new FrameConfigError(`missing root transform for frame ${parent}`);
        }
        for (const edge of childrenByParent.get(parent) ?? []) {
          if (visited.has(edge.child)) {
            throw new FrameConfigError('frame graph contains a cycle');
          }
          graph.roots.set(edge.child, root);
          graph.rootTransforms.set(edge.child, composeTransforms(parentTransform, edge.transform));
          stack.push(edge.child);
        }
        visited.add(parent);
      }
    }
    if (visited.size !== nodes.size) {
      throw new FrameConfigError('frame graph contains a cycle');
    }

    return graph;
  }

  public get knownFrames(): readonly string[] {
    return this.orderedFrames;
  }

  public canTransform(source: string, target: string): boolean {
    return this.lookupTransform(source, target) !== undefined;
  }

  public lookupTransform(source: string, target: string): RigidTransform | undefined {
    assertTransformFrameId(source, 'source');
    assertTransformFrameId(target, 'target');
    if (source === target) {
      return IDENTITY_TRANSFORM;
    }
    const sourceRoot = this.roots.get(source);
    const targetRoot = this.roots.get(target);
    if (sourceRoot === undefined || targetRoot === undefined || sourceRoot !== targetRoot) {
      return undefined;
    }
    const sourceFromRoot = this.rootTransforms.get(source);
    const targetFromRoot = this.rootTransforms.get(target);
    if (sourceFromRoot === undefined || targetFromRoot === undefined) {
      return undefined;
    }
    return composeTransforms(invertTransform(targetFromRoot), sourceFromRoot);
  }

  public transformPosition(position: LocalPosition, target: string): LocalPosition | undefined {
    const transform = this.lookupTransform(position.frame_id, target);
    if (transform === undefined) {
      return undefined;
    }
    if (
      !Number.isFinite(position.x) ||
      !Number.isFinite(position.y) ||
      !Number.isFinite(position.z)
    ) {
      throw new FrameConfigError('position coordinates must be finite');
    }
    const rotated = rotateVector(transform.rotation, position);
    return {
      frame_id: target,
      x: rotated.x + transform.translation.x,
      y: rotated.y + transform.translation.y,
      z: rotated.z + transform.translation.z,
    };
  }

  public transformPose(pose: Pose, target: string): Pose | undefined {
    const local = pose.position.local;
    if (local === undefined) {
      return undefined;
    }
    const transform = this.lookupTransform(local.frame_id, target);
    if (transform === undefined) {
      return undefined;
    }
    const transformedPosition = this.transformPosition(local, target);
    if (transformedPosition === undefined) {
      return undefined;
    }

    if (pose.orientation === undefined || pose.orientation_error !== undefined) {
      return {
        position: { local: transformedPosition },
        ...(pose.orientation_error === undefined
          ? {}
          : { orientation_error: pose.orientation_error }),
      };
    }

    const normalizedOrientation = tryNormalizeQuaternion(pose.orientation);
    if (normalizedOrientation === null) {
      const orientationError: ErrorDetail = {
        code: 'INVALID_ORIENTATION',
        message: 'orientation is not a finite unit quaternion',
      };
      return {
        position: { local: transformedPosition },
        orientation_error: orientationError,
      };
    }
    return {
      position: { local: transformedPosition },
      orientation: multiplyQuaternions(transform.rotation, normalizedOrientation),
    };
  }
}
