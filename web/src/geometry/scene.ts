import type { JsonObject, JsonValue, LocalPosition } from '../api/types';
import type { ConnectionStatus } from '../api/socket';
import type { DeviceRecord } from '../state/deviceMerge';
import type { TaskRecord } from '../state/taskMerge';
import type { TrajectoryPoint, TrajectoryState } from '../state/trajectory';
import { rotateVector, type FrameGraph } from './frameGraph';
import { worldToScreen, type ScreenPoint, type Viewport, type WorldPoint } from './viewport';

export interface DeviceProjection {
  deviceId: string;
  visible: boolean;
  reason: 'VISIBLE' | 'NO_LOCAL_POSE' | 'UNREACHABLE';
  rawFrameId: string | null;
  rawPosition: (WorldPoint & { z: number }) | null;
  displayedPosition: LocalPosition | null;
  yawDeg: number | null;
  screenYawDeg: number | null;
  arrowHidden: boolean;
}

export interface SceneDevice {
  projection: DeviceProjection;
  screen: ScreenPoint | null;
}

export interface ProjectedTrajectorySegment {
  deviceId: string;
  segment: number;
  screenPoints: ScreenPoint[];
  sourcePoints: TrajectoryPoint[];
}

export type DeviceClickAction =
  | { kind: 'details-only'; deviceId: string }
  | { kind: 'stay'; deviceId: string }
  | {
      kind: 'switch-and-focus';
      deviceId: string;
      frameId: string;
      position: WorldPoint;
    };

export type DraftInvalidationCode =
  | 'VIEW_CHANGED'
  | 'DEVICE_CHANGED'
  | 'CONNECTION_UNSYNCED'
  | 'DEVICE_OFFLINE'
  | 'LOCATION_MISSING'
  | 'FRAME_CHANGED'
  | 'STATE_INVALID'
  | 'CANCELLED'
  | 'ACCEPTED';

export type TargetBindingResult = { valid: true } | { valid: false; reason: DraftInvalidationCode };

function isJsonObject(value: JsonValue | undefined): value is JsonObject {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function normalizeDegrees(value: number): number {
  const normalized = ((((value + 180) % 360) + 360) % 360) - 180;
  return Object.is(normalized, -0) ? 0 : normalized;
}

export function projectDevice(
  record: DeviceRecord,
  graph: FrameGraph | null,
  viewFrame: string | null,
): DeviceProjection {
  const pose = record.state?.pose;
  const local = pose?.position.local;
  if (pose === undefined || local === undefined) {
    return {
      deviceId: record.device_id,
      visible: false,
      reason: 'NO_LOCAL_POSE',
      rawFrameId: null,
      rawPosition: null,
      displayedPosition: null,
      yawDeg: null,
      screenYawDeg: null,
      arrowHidden: true,
    };
  }
  const raw = {
    frameId: local.frame_id,
    position: { x: local.x, y: local.y, z: local.z },
  };
  if (graph === null || viewFrame === null) {
    return {
      deviceId: record.device_id,
      visible: false,
      reason: 'UNREACHABLE',
      rawFrameId: raw.frameId,
      rawPosition: raw.position,
      displayedPosition: null,
      yawDeg: null,
      screenYawDeg: null,
      arrowHidden: true,
    };
  }
  const transformed = graph.transformPose(pose, viewFrame);
  const displayed = transformed?.position.local;
  if (transformed === undefined || displayed === undefined) {
    return {
      deviceId: record.device_id,
      visible: false,
      reason: 'UNREACHABLE',
      rawFrameId: raw.frameId,
      rawPosition: raw.position,
      displayedPosition: null,
      yawDeg: null,
      screenYawDeg: null,
      arrowHidden: true,
    };
  }

  let yawDeg: number | null = null;
  let screenYawDeg: number | null = null;
  let arrowHidden = true;
  if (transformed.orientation !== undefined) {
    const forward = rotateVector(transformed.orientation, { x: 1, y: 0, z: 0 });
    if (Math.hypot(forward.x, forward.y) >= 1e-6) {
      yawDeg = normalizeDegrees((Math.atan2(forward.y, forward.x) * 180) / Math.PI);
      screenYawDeg = normalizeDegrees((Math.atan2(-forward.y, forward.x) * 180) / Math.PI);
      arrowHidden = false;
    }
  }

  return {
    deviceId: record.device_id,
    visible: true,
    reason: 'VISIBLE',
    rawFrameId: raw.frameId,
    rawPosition: raw.position,
    displayedPosition: displayed,
    yawDeg,
    screenYawDeg,
    arrowHidden,
  };
}

export function projectDevicesForScene(
  records: readonly DeviceRecord[],
  graph: FrameGraph | null,
  viewFrame: string | null,
  viewport: Viewport,
  width: number,
  height: number,
): SceneDevice[] {
  return records.map((record) => {
    const projection = projectDevice(record, graph, viewFrame);
    const displayed = projection.displayedPosition;
    return {
      projection,
      screen:
        displayed === null
          ? null
          : worldToScreen({ x: displayed.x, y: displayed.y }, viewport, width, height),
    };
  });
}

export function resolveDeviceClick(
  record: DeviceRecord,
  graph: FrameGraph | null,
  currentFrame: string | null,
): DeviceClickAction {
  const local = record.state?.pose?.position.local;
  if (local === undefined) {
    return { kind: 'details-only', deviceId: record.device_id };
  }
  if (
    (currentFrame !== null && currentFrame === local.frame_id) ||
    (graph !== null && currentFrame !== null && graph.canTransform(local.frame_id, currentFrame))
  ) {
    return { kind: 'stay', deviceId: record.device_id };
  }
  return {
    kind: 'switch-and-focus',
    deviceId: record.device_id,
    frameId: local.frame_id,
    position: { x: local.x, y: local.y },
  };
}

function collectFrameIds(value: JsonValue | undefined, output: Set<string>): void {
  if (Array.isArray(value)) {
    for (const entry of value) {
      collectFrameIds(entry, output);
    }
    return;
  }
  if (!isJsonObject(value)) {
    return;
  }
  for (const [key, entry] of Object.entries(value)) {
    if (key === 'frame_id' && typeof entry === 'string' && entry.trim() === entry && entry !== '') {
      output.add(entry);
    } else {
      collectFrameIds(entry, output);
    }
  }
}

export function candidateFrames(
  graph: FrameGraph | null,
  devices: readonly DeviceRecord[],
  tasks: readonly TaskRecord[],
  currentFrame: string | null,
): string[] {
  const result = new Set<string>();
  for (const frame of graph?.knownFrames ?? []) {
    result.add(frame);
  }
  for (const device of devices) {
    const frame = device.state?.pose?.position.local?.frame_id;
    if (frame !== undefined) {
      result.add(frame);
    }
  }
  for (const task of tasks) {
    if (task.params !== null) {
      const frames = new Set<string>();
      collectFrameIds(task.params, frames);
      for (const frame of frames) {
        result.add(frame);
      }
    }
  }
  if (currentFrame !== null && currentFrame.trim() === currentFrame && currentFrame !== '') {
    result.add(currentFrame);
  }
  return [...result];
}

export function extractTaskTarget(task: TaskRecord): LocalPosition | null {
  if (task.params === null) {
    return null;
  }
  const target = task.params['target'];
  if (!isJsonObject(target)) {
    return null;
  }
  const local = target['local'];
  if (!isJsonObject(local)) {
    return null;
  }
  const frameId = local['frame_id'];
  const x = local['x'];
  const y = local['y'];
  const z = local['z'];
  if (
    typeof frameId !== 'string' ||
    frameId.trim() !== frameId ||
    frameId === '' ||
    typeof x !== 'number' ||
    !Number.isFinite(x) ||
    typeof y !== 'number' ||
    !Number.isFinite(y) ||
    typeof z !== 'number' ||
    !Number.isFinite(z)
  ) {
    return null;
  }
  return { frame_id: frameId, x, y, z };
}

export function projectTrajectoryPoints(
  deviceId: string,
  points: readonly TrajectoryPoint[],
  graph: FrameGraph | null,
  viewFrame: string | null,
  viewport: Viewport,
  width: number,
  height: number,
): ProjectedTrajectorySegment[] {
  if (graph === null || viewFrame === null) {
    return [];
  }
  const segments: ProjectedTrajectorySegment[] = [];
  let active: ProjectedTrajectorySegment | null = null;
  for (const point of points) {
    const transformed =
      graph.transformPosition(
        {
          frame_id: point.frame_id,
          x: point.x,
          y: point.y,
          z: point.z,
        },
        viewFrame,
      ) ?? null;
    if (transformed === null) {
      if (active !== null) {
        segments.push(active);
        active = null;
      }
      continue;
    }
    if (active === null || active.segment !== point.segment) {
      if (active !== null) {
        segments.push(active);
      }
      active = {
        deviceId,
        segment: point.segment,
        screenPoints: [],
        sourcePoints: [],
      };
    }
    active.screenPoints.push(
      worldToScreen({ x: transformed.x, y: transformed.y }, viewport, width, height),
    );
    active.sourcePoints.push(point);
  }
  if (active !== null) {
    segments.push(active);
  }
  return segments.filter((segment) => segment.screenPoints.length > 0);
}

export function projectTrajectories(
  trajectory: TrajectoryState,
  graph: FrameGraph | null,
  viewFrame: string | null,
  viewport: Viewport,
  width: number,
  height: number,
): ProjectedTrajectorySegment[] {
  const projected: ProjectedTrajectorySegment[] = [];
  for (const [deviceId, deviceTrajectory] of Object.entries(trajectory.devices)) {
    projected.push(
      ...projectTrajectoryPoints(
        deviceId,
        deviceTrajectory.points,
        graph,
        viewFrame,
        viewport,
        width,
        height,
      ),
    );
  }
  return projected;
}

export function evaluateTargetBinding(input: {
  deviceId: string;
  frameId: string;
  selectedDeviceId: string | null;
  currentFrame: string | null;
  connectionStatus: ConnectionStatus;
  record: DeviceRecord | undefined;
}): TargetBindingResult {
  if (input.connectionStatus !== 'synced') {
    return { valid: false, reason: 'CONNECTION_UNSYNCED' };
  }
  if (input.selectedDeviceId !== input.deviceId) {
    return { valid: false, reason: 'DEVICE_CHANGED' };
  }
  if (input.currentFrame !== input.frameId) {
    return { valid: false, reason: 'VIEW_CHANGED' };
  }
  if (input.record === undefined) {
    return { valid: false, reason: 'DEVICE_CHANGED' };
  }
  if (input.record.state !== null && !input.record.state.connected) {
    return { valid: false, reason: 'DEVICE_OFFLINE' };
  }
  if (
    input.record.stateError !== null ||
    input.record.stateStale ||
    input.record.frameConflict ||
    input.record.needsStateRequery
  ) {
    return { valid: false, reason: 'STATE_INVALID' };
  }
  if (input.record.state === null) {
    return { valid: false, reason: 'DEVICE_OFFLINE' };
  }
  const local = input.record.state.pose?.position.local;
  if (local === undefined) {
    return { valid: false, reason: 'LOCATION_MISSING' };
  }
  if (local.frame_id !== input.frameId) {
    return { valid: false, reason: 'FRAME_CHANGED' };
  }
  return { valid: true };
}

export function draftInvalidationMessage(code: DraftInvalidationCode): string {
  switch (code) {
    case 'VIEW_CHANGED':
      return '视图已切换，选点草稿已失效';
    case 'DEVICE_CHANGED':
      return '所选设备已改变，选点草稿已失效';
    case 'CONNECTION_UNSYNCED':
      return '连接未同步，选点草稿已失效';
    case 'DEVICE_OFFLINE':
      return '设备已离线，选点草稿已失效';
    case 'LOCATION_MISSING':
      return '设备失去定位，选点草稿已失效';
    case 'FRAME_CHANGED':
      return '设备定位 Frame 已变化，选点草稿已失效';
    case 'STATE_INVALID':
      return '设备状态待确认，选点草稿已失效';
    case 'CANCELLED':
      return '已取消选点';
    case 'ACCEPTED':
      return '目标已提交';
  }
}
