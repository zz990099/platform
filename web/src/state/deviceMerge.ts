import type { Device, DeviceBase, DeviceState, ErrorDetail, Pose, Resource } from '../api/types';
import type { ConnectionStatus } from '../api/socket';

export interface DeviceRecord {
  device_id: string;
  description: DeviceBase | null;
  state: DeviceState | null;
  lastKnownPose: Pose | null;
  stateError: ErrorDetail | null;
  stateStale: boolean;
  resource: Resource;
  resourceError: ErrorDetail | null;
  resourceStale: boolean;
  frameConflict: boolean;
  needsCatalogRefresh: boolean;
  needsStateRequery: boolean;
}

export interface DeviceCache {
  generation: number;
  version: number;
  order: string[];
  records: Record<string, DeviceRecord>;
  lastStateEventVersion: Record<string, number>;
}

export interface DeviceRequestToken {
  generation: number;
  version: number;
}

function hasOwn(record: Readonly<Record<string, unknown>>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(record, key);
}

function unknownResource(): Resource {
  return { status: 'UNKNOWN' };
}

function createDeviceRecord(deviceId: string): DeviceRecord {
  return {
    device_id: deviceId,
    description: null,
    state: null,
    lastKnownPose: null,
    stateError: null,
    stateStale: false,
    resource: unknownResource(),
    resourceError: null,
    resourceStale: false,
    frameConflict: false,
    needsCatalogRefresh: true,
    needsStateRequery: false,
  };
}

function descriptionFromDevice(device: Device): DeviceBase {
  return {
    device_id: device.device_id,
    name: device.name,
    device_type: device.device_type,
    adapter_name: device.adapter_name,
    supported_actions: device.supported_actions,
    supported_services: device.supported_services,
    supported_events: device.supported_events,
  };
}

function observedAtMs(state: DeviceState | null): number {
  if (state?.observed_at === undefined) {
    return Number.NEGATIVE_INFINITY;
  }
  const value = Date.parse(state.observed_at);
  return Number.isNaN(value) ? Number.NEGATIVE_INFINITY : value;
}

function localFrameId(state: DeviceState | null): string | null {
  return state?.pose?.position.local?.frame_id ?? null;
}

function poseConflicts(left: DeviceState | null, rightPose: Pose): boolean {
  const leftFrame = localFrameId(left);
  const rightFrame = rightPose.position.local?.frame_id ?? null;
  if (leftFrame !== null && rightFrame !== null) {
    return leftFrame !== rightFrame;
  }
  return left?.pose !== undefined && leftFrame === null && rightFrame !== null;
}

function mergeLiveState(
  existing: DeviceState | null,
  incoming: DeviceState,
): { state: DeviceState; frameConflict: boolean } {
  const incomingPose = incoming.pose;
  const existingObserved = observedAtMs(existing);
  const incomingObserved = observedAtMs(incoming);

  if (incomingPose === undefined) {
    if (existing?.pose !== undefined && incomingObserved < existingObserved) {
      return {
        state: {
          ...existing,
          device_id: incoming.device_id,
          connected: incoming.connected,
        },
        frameConflict: false,
      };
    }
    return {
      state: {
        device_id: incoming.device_id,
        connected: incoming.connected,
        ...(incoming.observed_at === undefined ? {} : { observed_at: incoming.observed_at }),
      },
      frameConflict: false,
    };
  }

  if (existing?.pose === undefined || incomingObserved > existingObserved) {
    return { state: incoming, frameConflict: false };
  }
  if (incomingObserved < existingObserved) {
    return {
      state: {
        ...existing,
        device_id: incoming.device_id,
        connected: incoming.connected,
      },
      frameConflict: false,
    };
  }
  if (poseConflicts(existing, incomingPose)) {
    return {
      state: {
        ...existing,
        connected: incoming.connected,
      },
      frameConflict: true,
    };
  }
  return {
    state: {
      ...existing,
      connected: incoming.connected,
      battery_percent: incoming.battery_percent ?? existing.battery_percent,
      pose: {
        ...existing.pose,
        orientation: existing.pose.orientation ?? incomingPose.orientation,
      },
    },
    frameConflict: false,
  };
}

export function createDeviceCache(generation = 0): DeviceCache {
  return {
    generation,
    version: 0,
    order: [],
    records: {},
    lastStateEventVersion: {},
  };
}

export function beginDeviceGeneration(cache: DeviceCache, generation: number): DeviceCache {
  if (cache.generation === generation) {
    return cache;
  }
  return {
    ...cache,
    generation,
    version: cache.version + 1,
    lastStateEventVersion: {},
  };
}

export function deviceRequestToken(cache: DeviceCache): DeviceRequestToken {
  return { generation: cache.generation, version: cache.version };
}

export function applyDeviceStateEvent(
  cache: DeviceCache,
  incoming: DeviceState,
  generation: number,
): DeviceCache {
  if (generation !== cache.generation) {
    return cache;
  }
  const existing = hasOwn(cache.records, incoming.device_id)
    ? cache.records[incoming.device_id]
    : undefined;
  const base = existing ?? createDeviceRecord(incoming.device_id);
  const merged = mergeLiveState(base.state, incoming);
  const version = cache.version + 1;
  const lastKnownPose = merged.state.pose ?? base.lastKnownPose;

  return {
    ...cache,
    version,
    records: {
      ...cache.records,
      [incoming.device_id]: {
        ...base,
        state: merged.state,
        lastKnownPose,
        stateError: null,
        stateStale: false,
        frameConflict: merged.frameConflict,
        needsCatalogRefresh: base.description === null,
        needsStateRequery: false,
      },
    },
    lastStateEventVersion: {
      ...cache.lastStateEventVersion,
      [incoming.device_id]: version,
    },
  };
}

function applyDeviceResponse(
  existing: DeviceRecord,
  device: Device,
  token: DeviceRequestToken,
  lastEventVersion: number,
): DeviceRecord {
  const hadConcurrentEvent = lastEventVersion > token.version;
  const responseState = device.state;
  const baseState = existing.state;
  let state: DeviceState | null = baseState;
  let frameConflict = existing.frameConflict;
  let needsStateRequery = existing.needsStateRequery;

  if (responseState !== undefined) {
    if (hadConcurrentEvent) {
      const incomingPose = responseState.pose;
      if (
        incomingPose !== undefined &&
        baseState !== null &&
        poseConflicts(baseState, incomingPose) &&
        observedAtMs(baseState) === observedAtMs(responseState)
      ) {
        frameConflict = true;
      } else if (
        incomingPose !== undefined &&
        (baseState?.pose === undefined || observedAtMs(responseState) > observedAtMs(baseState))
      ) {
        state = {
          ...responseState,
          connected: baseState?.connected ?? responseState.connected,
        };
        frameConflict = false;
      }
      needsStateRequery =
        baseState !== null && baseState.connected !== responseState.connected
          ? true
          : existing.needsStateRequery;
    } else {
      const responseObserved = observedAtMs(responseState);
      const existingObserved = observedAtMs(baseState);
      const staleConnectionConflict =
        baseState !== null &&
        responseState.connected !== baseState.connected &&
        responseObserved <= existingObserved;
      if (staleConnectionConflict) {
        state = baseState;
        const incomingPose = responseState.pose;
        frameConflict =
          incomingPose !== undefined &&
          poseConflicts(baseState, incomingPose) &&
          responseObserved === existingObserved
            ? true
            : existing.frameConflict;
        needsStateRequery = true;
      } else {
        const merged = mergeLiveState(baseState, responseState);
        state = merged.state;
        frameConflict = merged.frameConflict;
        needsStateRequery = false;
      }
    }
  }

  const hasState = responseState !== undefined && device.state_error === undefined;
  const stateStale = device.state_error !== undefined;
  const lastKnownPose = state?.pose ?? existing.lastKnownPose;
  return {
    device_id: device.device_id,
    description: descriptionFromDevice(device),
    state,
    lastKnownPose,
    stateError: device.state_error ?? null,
    stateStale,
    resource: device.resource,
    resourceError: device.resource_error ?? null,
    resourceStale: device.resource_error !== undefined,
    frameConflict,
    needsCatalogRefresh: false,
    needsStateRequery: hasState ? needsStateRequery : existing.needsStateRequery,
  };
}

export function applyDeviceListResponse(
  cache: DeviceCache,
  devices: readonly Device[],
  token: DeviceRequestToken,
): DeviceCache {
  if (token.generation !== cache.generation) {
    return cache;
  }
  const records = { ...cache.records };
  for (const device of devices) {
    const existing = hasOwn(records, device.device_id)
      ? records[device.device_id]
      : createDeviceRecord(device.device_id);
    if (existing === undefined) {
      throw new Error('device record disappeared during merge');
    }
    records[device.device_id] = applyDeviceResponse(
      existing,
      device,
      token,
      cache.lastStateEventVersion[device.device_id] ?? 0,
    );
  }
  return {
    ...cache,
    version: cache.version + 1,
    order: devices.map((device) => device.device_id),
    records,
  };
}

export function applyDeviceDetailResponse(
  cache: DeviceCache,
  device: Device,
  token: DeviceRequestToken,
): DeviceCache {
  if (token.generation !== cache.generation) {
    return cache;
  }
  const existing = hasOwn(cache.records, device.device_id)
    ? cache.records[device.device_id]
    : createDeviceRecord(device.device_id);
  if (existing === undefined) {
    throw new Error('device record disappeared during detail merge');
  }
  return {
    ...cache,
    version: cache.version + 1,
    records: {
      ...cache.records,
      [device.device_id]: applyDeviceResponse(
        existing,
        device,
        token,
        cache.lastStateEventVersion[device.device_id] ?? 0,
      ),
    },
  };
}

export function markDeviceCatalogFailed(
  cache: DeviceCache,
  token: DeviceRequestToken,
): DeviceCache {
  if (token.generation !== cache.generation) {
    return cache;
  }
  const records: Record<string, DeviceRecord> = {};
  for (const [deviceId, record] of Object.entries(cache.records)) {
    records[deviceId] = {
      ...record,
      stateStale: true,
      resourceStale: true,
    };
  }
  return {
    ...cache,
    version: cache.version + 1,
    records,
  };
}

export function markDeviceUnavailable(
  cache: DeviceCache,
  deviceId: string,
  error: ErrorDetail,
): DeviceCache {
  const existing = hasOwn(cache.records, deviceId)
    ? cache.records[deviceId]
    : createDeviceRecord(deviceId);
  if (existing === undefined) {
    throw new Error('device record disappeared during failure merge');
  }
  return {
    ...cache,
    version: cache.version + 1,
    records: {
      ...cache.records,
      [deviceId]: {
        ...existing,
        stateError: error,
        stateStale: true,
        resourceStale: true,
      },
    },
  };
}

export function deviceNeedsCatalogRefresh(cache: DeviceCache): string[] {
  return Object.values(cache.records)
    .filter((record) => record.needsCatalogRefresh)
    .map((record) => record.device_id);
}

export function deviceNeedsStateRequery(cache: DeviceCache): string[] {
  return Object.values(cache.records)
    .filter((record) => record.needsStateRequery)
    .map((record) => record.device_id);
}

export function orderedDeviceRecords(cache: DeviceCache): DeviceRecord[] {
  const ordered: DeviceRecord[] = [];
  const seen = new Set<string>();
  for (const deviceId of cache.order) {
    const record = cache.records[deviceId];
    if (record !== undefined) {
      ordered.push(record);
      seen.add(deviceId);
    }
  }
  for (const [deviceId, record] of Object.entries(cache.records)) {
    if (!seen.has(deviceId)) {
      ordered.push(record);
    }
  }
  return ordered;
}

export function canPickDevice(record: DeviceRecord, connectionStatus: ConnectionStatus): boolean {
  return (
    connectionStatus === 'synced' &&
    record.description !== null &&
    record.state?.connected === true &&
    record.state.pose !== undefined &&
    'local' in record.state.pose.position &&
    !record.stateStale &&
    record.stateError === null &&
    !record.frameConflict &&
    !record.needsCatalogRefresh &&
    !record.needsStateRequery
  );
}
