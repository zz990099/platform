import { describe, expect, it } from 'vitest';

import type { Device, DeviceState, Pose } from '../api/types';
import { devicesFixture, makeDeviceState } from '../test/fixtures';
import {
  applyDeviceDetailResponse,
  applyDeviceListResponse,
  applyDeviceStateEvent,
  beginDeviceGeneration,
  canPickDevice,
  createDeviceCache,
  deviceNeedsCatalogRefresh,
  deviceNeedsStateRequery,
  deviceRequestToken,
  markDeviceCatalogFailed,
  markDeviceUnavailable,
  orderedDeviceRecords,
} from './deviceMerge';

function baseDevice(): Device {
  const device = devicesFixture.devices.find((item) => item.device_id === 'UAV-001');
  if (device === undefined) {
    throw new Error('UAV fixture missing');
  }
  return device;
}

function localPose(frameId: string, x: number, y: number, z = 0): Pose {
  return {
    position: { local: { frame_id: frameId, x, y, z } },
    orientation: { x: 0, y: 0, z: 0, w: 1 },
  };
}

describe('device generation and live state merge', () => {
  it('tracks generations and ignores events from older generations', () => {
    const base = createDeviceCache(1);
    expect(beginDeviceGeneration(base, 1)).toBe(base);
    const next = beginDeviceGeneration(base, 2);
    expect(next.generation).toBe(2);
    expect(deviceRequestToken(next)).toEqual({ generation: 2, version: 1 });

    const event = makeDeviceState();
    expect(applyDeviceStateEvent(next, event, 1)).toBe(next);
  });

  it('creates an orphan placeholder and updates valid newer observations', () => {
    let cache = createDeviceCache(1);
    const first = makeDeviceState({
      observed_at: '2026-12-26T10:00:00Z',
    });
    cache = applyDeviceStateEvent(cache, first, 1);
    const record = cache.records[first.device_id];
    expect(record?.description).toBeNull();
    expect(record?.needsCatalogRefresh).toBe(true);
    expect(record?.state?.connected).toBe(true);
    expect(record?.lastKnownPose).toEqual(first.pose);
    expect(deviceNeedsCatalogRefresh(cache)).toEqual([first.device_id]);

    const next = makeDeviceState({
      observed_at: '2026-12-26T10:00:05Z',
      pose: localPose('map2', 20, 6, 1),
      battery_percent: 77,
    });
    cache = applyDeviceStateEvent(cache, next, 1);
    expect(cache.records[first.device_id]?.state?.pose).toEqual(next.pose);
    expect(cache.records[first.device_id]?.state?.battery_percent).toBe(77);
    expect(cache.records[first.device_id]?.lastKnownPose).toEqual(next.pose);
  });

  it('keeps newer pose on late events while updating connection state independently', () => {
    let cache = createDeviceCache(1);
    const latest = makeDeviceState({
      observed_at: '2026-12-26T10:00:10Z',
      pose: localPose('map2', 30, 8),
    });
    cache = applyDeviceStateEvent(cache, latest, 1);
    const late = makeDeviceState({
      connected: false,
      observed_at: '2026-12-26T10:00:05Z',
      pose: localPose('map2', 1, 1),
    });
    cache = applyDeviceStateEvent(cache, late, 1);
    expect(cache.records[latest.device_id]?.state?.connected).toBe(false);
    expect(cache.records[latest.device_id]?.state?.pose).toEqual(latest.pose);
    expect(cache.records[latest.device_id]?.frameConflict).toBe(false);
  });

  it('merges same-time same-frame data, flags frame conflicts, and preserves last-known pose', () => {
    let cache = createDeviceCache(1);
    const first = makeDeviceState({
      observed_at: '2026-12-26T10:00:10Z',
      pose: localPose('map2', 10, 5),
      battery_percent: 80,
    });
    cache = applyDeviceStateEvent(cache, first, 1);

    const sameFrame = makeDeviceState({
      connected: false,
      observed_at: first.observed_at,
      pose: { position: localPose('map2', 99, 99).position },
      battery_percent: 70,
    });
    cache = applyDeviceStateEvent(cache, sameFrame, 1);
    expect(cache.records[first.device_id]?.state?.connected).toBe(false);
    expect(cache.records[first.device_id]?.state?.battery_percent).toBe(70);
    expect(cache.records[first.device_id]?.state?.pose?.position).toEqual(first.pose?.position);

    const conflict = makeDeviceState({
      observed_at: first.observed_at,
      pose: localPose('map1', 10, 5),
    });
    cache = applyDeviceStateEvent(cache, conflict, 1);
    expect(cache.records[first.device_id]?.frameConflict).toBe(true);
    expect(cache.records[first.device_id]?.state?.pose?.position).toEqual(first.pose?.position);

    const loss = makeDeviceState({
      observed_at: '2026-12-26T10:00:20Z',
      pose: undefined,
    });
    cache = applyDeviceStateEvent(cache, loss, 1);
    expect(cache.records[first.device_id]?.state?.pose).toBeUndefined();
    expect(cache.records[first.device_id]?.lastKnownPose).toEqual(first.pose);

    const olderLoss = makeDeviceState({
      observed_at: '2026-12-26T10:00:01Z',
      pose: undefined,
    });
    let withPose = applyDeviceStateEvent(createDeviceCache(1), first, 1);
    withPose = applyDeviceStateEvent(withPose, olderLoss, 1);
    expect(withPose.records[first.device_id]?.state?.pose).toEqual(first.pose);
  });
});

describe('device snapshot response merge', () => {
  it('merges list and detail responses while preserving errors and order', () => {
    let cache = createDeviceCache(1);
    cache = applyDeviceListResponse(cache, devicesFixture.devices, deviceRequestToken(cache));
    expect(cache.order).toEqual(['ROBOT-001', 'UAV-001', 'DOG-001']);
    expect(orderedDeviceRecords(cache).map((record) => record.device_id)).toEqual([
      'ROBOT-001',
      'UAV-001',
      'DOG-001',
    ]);
    const dog = cache.records['DOG-001'];
    expect(dog?.state?.connected).toBe(false);
    expect(dog?.needsCatalogRefresh).toBe(false);

    const detail = baseDevice();
    const detailWithError: Device = {
      ...detail,
      state: undefined,
      state_error: { code: 'UNAVAILABLE', message: 'state unavailable' },
      resource: { status: 'UNKNOWN' },
      resource_error: { code: 'TIMEOUT', message: 'resource timeout' },
    };
    cache = applyDeviceDetailResponse(cache, detailWithError, deviceRequestToken(cache));
    const record = cache.records[detail.device_id];
    expect(record?.stateStale).toBe(true);
    expect(record?.resourceStale).toBe(true);
    expect(record?.stateError?.code).toBe('UNAVAILABLE');
    expect(record?.resourceError?.code).toBe('TIMEOUT');
    expect(record?.state?.connected).toBe(true);

    expect(applyDeviceDetailResponse(cache, detail, { generation: 0, version: 0 })).toBe(cache);
  });

  it('preserves a newer connection event and requests one state re-query', () => {
    let cache = createDeviceCache(1);
    const request = deviceRequestToken(cache);
    cache = applyDeviceStateEvent(
      cache,
      makeDeviceState({ connected: false, observed_at: '2026-12-26T10:00:00Z' }),
      1,
    );
    const responseDevice: Device = {
      ...baseDevice(),
      state: makeDeviceState({
        connected: true,
        observed_at: '2026-12-26T10:00:00Z',
        pose: localPose('map2', 10, 5),
      }),
    };
    cache = applyDeviceListResponse(cache, [responseDevice], request);
    const record = cache.records[responseDevice.device_id];
    expect(record?.state?.connected).toBe(false);
    expect(record?.needsStateRequery).toBe(true);
    expect(deviceNeedsStateRequery(cache)).toEqual([responseDevice.device_id]);

    const sameTimeConflict: Device = {
      ...responseDevice,
      state: makeDeviceState({
        connected: true,
        observed_at: '2026-12-26T10:00:00Z',
        pose: localPose('map1', 10, 5),
      }),
    };
    const conflictCache = applyDeviceListResponse(cache, [sameTimeConflict], request);
    expect(conflictCache.records[responseDevice.device_id]?.frameConflict).toBe(true);

    const newerPose: Device = {
      ...responseDevice,
      state: makeDeviceState({
        connected: true,
        observed_at: '2026-12-26T10:00:05Z',
        pose: localPose('map2', 30, 10),
      }),
    };
    const newerCache = applyDeviceListResponse(cache, [newerPose], request);
    expect(newerCache.records[responseDevice.device_id]?.state?.pose).toEqual(
      newerPose.state?.pose,
    );
    expect(newerCache.records[responseDevice.device_id]?.state?.connected).toBe(false);
  });

  it('does not let a newer request with an older snapshot overwrite live connection state', () => {
    let cache = createDeviceCache(1);
    cache = applyDeviceStateEvent(
      cache,
      makeDeviceState({
        connected: false,
        observed_at: '2026-12-26T10:00:20Z',
        pose: localPose('map2', 12, 6),
      }),
      1,
    );
    const staleResponse: Device = {
      ...baseDevice(),
      state: makeDeviceState({
        connected: true,
        observed_at: '2026-12-26T10:00:00Z',
        pose: localPose('map2', 10, 5),
      }),
    };
    const merged = applyDeviceListResponse(cache, [staleResponse], deviceRequestToken(cache));
    const record = merged.records[staleResponse.device_id];
    expect(record?.state?.connected).toBe(false);
    expect(record?.state?.observed_at).toBe('2026-12-26T10:00:20Z');
    expect(record?.needsStateRequery).toBe(true);
  });

  it('marks catalog and single-device failures stale without discarding snapshots', () => {
    let cache = createDeviceCache(1);
    cache = applyDeviceListResponse(cache, [baseDevice()], deviceRequestToken(cache));
    const token = deviceRequestToken(cache);
    const failed = markDeviceCatalogFailed(cache, token);
    expect(failed.records[baseDevice().device_id]?.stateStale).toBe(true);
    expect(failed.records[baseDevice().device_id]?.resourceStale).toBe(true);
    expect(markDeviceCatalogFailed(cache, { generation: 0, version: 0 })).toBe(cache);

    const unavailable = markDeviceUnavailable(failed, baseDevice().device_id, {
      code: 'DEVICE_READ_FAILED',
      message: 'read failed',
    });
    expect(unavailable.records[baseDevice().device_id]?.stateError?.code).toBe(
      'DEVICE_READ_FAILED',
    );
    expect(unavailable.records[baseDevice().device_id]?.state).toEqual(
      cache.records[baseDevice().device_id]?.state,
    );

    const orphan = markDeviceUnavailable(createDeviceCache(1), 'orphan', {
      code: 'FAILED',
      message: 'failed',
    });
    expect(orphan.records['orphan']?.needsCatalogRefresh).toBe(true);
  });

  it('orders orphan events after directory entries and gates picking on fresh state', () => {
    let cache = createDeviceCache(1);
    cache = applyDeviceListResponse(cache, [baseDevice()], deviceRequestToken(cache));
    const orphanState: DeviceState = makeDeviceState({ device_id: 'ORPHAN-001', connected: false });
    cache = applyDeviceStateEvent(cache, orphanState, 1);
    expect(orderedDeviceRecords(cache).map((record) => record.device_id)).toEqual([
      baseDevice().device_id,
      'ORPHAN-001',
    ]);

    const record = cache.records[baseDevice().device_id];
    if (record === undefined) {
      throw new Error('base record missing');
    }
    expect(canPickDevice(record, 'synced')).toBe(true);
    expect(canPickDevice(record, 'unsynced')).toBe(false);
    expect(canPickDevice({ ...record, stateStale: true }, 'synced')).toBe(false);
    expect(canPickDevice({ ...record, stateError: { code: 'X', message: 'x' } }, 'synced')).toBe(
      false,
    );
    expect(canPickDevice({ ...record, frameConflict: true }, 'synced')).toBe(false);
    expect(canPickDevice({ ...record, needsStateRequery: true }, 'synced')).toBe(false);
    expect(canPickDevice({ ...record, description: null }, 'synced')).toBe(false);
    expect(canPickDevice({ ...record, state: null }, 'synced')).toBe(false);
    expect(
      canPickDevice(
        {
          ...record,
          state: {
            ...record.state,
            connected: false,
          } as DeviceState,
        },
        'synced',
      ),
    ).toBe(false);
    expect(
      canPickDevice(
        {
          ...record,
          state: {
            ...record.state,
            connected: true,
            pose: {
              position: { geo: { latitude: 1, longitude: 2, altitude: 0 } },
            },
          } as DeviceState,
        },
        'synced',
      ),
    ).toBe(false);
  });
});
