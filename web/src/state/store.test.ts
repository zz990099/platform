import { beforeEach, describe, expect, it } from 'vitest';

import type { SubmitTaskRequest } from '../api/types';
import { createViewport } from '../geometry/viewport';
import { makeDeviceState } from '../test/fixtures';
import { useWorkbenchStore } from './store';

beforeEach(() => {
  useWorkbenchStore.getState().resetInteraction();
});

describe('workbench interaction store', () => {
  it('tracks connection, selection, and unavailable tasks independently', () => {
    const store = useWorkbenchStore.getState();
    store.setConnectionStatus('synced');
    store.selectDevice('UAV-001');
    store.selectTask('task-1');
    expect(useWorkbenchStore.getState()).toMatchObject({
      connectionStatus: 'synced',
      selectedDeviceId: 'UAV-001',
      selectedTaskId: 'task-1',
      unavailableTaskId: null,
    });

    store.markTaskUnavailable('other-task');
    expect(useWorkbenchStore.getState().selectedTaskId).toBe('task-1');
    expect(useWorkbenchStore.getState().unavailableTaskId).toBe('other-task');

    store.markTaskUnavailable('task-1');
    expect(useWorkbenchStore.getState().selectedTaskId).toBeNull();
    expect(useWorkbenchStore.getState().unavailableTaskId).toBe('task-1');

    store.selectTask('task-2');
    expect(useWorkbenchStore.getState().unavailableTaskId).toBeNull();
  });

  it('keeps map task selection while switching right-panel detail mode', () => {
    const store = useWorkbenchStore.getState();
    store.selectDevice('UAV-001');
    expect(useWorkbenchStore.getState().detailKind).toBe('device');
    store.selectTask('task-1');
    expect(useWorkbenchStore.getState()).toMatchObject({
      selectedDeviceId: 'UAV-001',
      selectedTaskId: 'task-1',
      detailKind: 'task',
    });
    store.selectDevice('ROBOT-001');
    expect(useWorkbenchStore.getState()).toMatchObject({
      selectedDeviceId: 'ROBOT-001',
      selectedTaskId: 'task-1',
      detailKind: 'device',
    });
    store.markTaskUnavailable('task-1');
    expect(useWorkbenchStore.getState()).toMatchObject({
      selectedTaskId: null,
      detailKind: 'device',
    });

    store.selectTask('task-2');
    store.selectDevice(null);
    expect(useWorkbenchStore.getState().detailKind).toBe('task');
    store.markTaskUnavailable('task-2');
    expect(useWorkbenchStore.getState().detailKind).toBeNull();
  });

  it('records trajectory observations and resets all interaction state', () => {
    const state = makeDeviceState({ observed_at: '2026-12-26T10:00:00Z' });
    useWorkbenchStore.getState().recordTrajectory('UAV-001', state);
    expect(useWorkbenchStore.getState().trajectory.devices['UAV-001']?.points).toHaveLength(1);

    useWorkbenchStore.getState().selectDevice('UAV-001');
    useWorkbenchStore.getState().resetInteraction();
    expect(useWorkbenchStore.getState()).toMatchObject({
      connectionStatus: 'connecting',
      selectedDeviceId: null,
      selectedTaskId: null,
      unavailableTaskId: null,
    });
    expect(useWorkbenchStore.getState().trajectory.devices).toEqual({});
  });

  it('starts a new trajectory segment when the connection becomes unsynced', () => {
    const store = useWorkbenchStore.getState();
    store.setConnectionStatus('synced');
    store.recordTrajectory('UAV-001', makeDeviceState({ observed_at: '2026-12-26T10:00:00Z' }));
    expect(useWorkbenchStore.getState().trajectory.devices['UAV-001']).toMatchObject({
      segment: 1,
      last: { segment: 1 },
    });

    store.setConnectionStatus('unsynced');
    expect(useWorkbenchStore.getState().trajectory.devices['UAV-001']).toMatchObject({
      segment: 2,
      last: null,
    });
    expect(
      useWorkbenchStore
        .getState()
        .trajectory.devices['UAV-001']?.points.map((point) => point.segment),
    ).toEqual([1]);

    store.setConnectionStatus('unsynced');
    expect(useWorkbenchStore.getState().trajectory.devices['UAV-001']?.segment).toBe(2);

    store.setConnectionStatus('synced');
    store.recordTrajectory('UAV-001', makeDeviceState({ observed_at: '2026-12-26T10:00:05Z' }));
    expect(
      useWorkbenchStore
        .getState()
        .trajectory.devices['UAV-001']?.points.map((point) => point.segment),
    ).toEqual([1, 2]);
  });

  it('stores independent frame viewports and can focus without losing scale', () => {
    const store = useWorkbenchStore.getState();
    store.setViewport('map2', createViewport(1, 2, 7));
    store.setCurrentFrame('map2');
    store.focusView('map2', 10, 20);
    expect(useWorkbenchStore.getState().currentFrame).toBe('map2');
    expect(useWorkbenchStore.getState().viewports['map2']).toEqual({
      centerX: 10,
      centerY: 20,
      scale: 7,
    });

    store.focusView('map3', 5, 6);
    expect(useWorkbenchStore.getState().currentFrame).toBe('map3');
    expect(useWorkbenchStore.getState().viewports['map3']).toEqual({
      centerX: 5,
      centerY: 6,
      scale: 4,
    });
    expect(useWorkbenchStore.getState().viewports['map2']).toEqual({
      centerX: 10,
      centerY: 20,
      scale: 7,
    });
  });

  it('tracks picking drafts and invalidates them on view, device, and connection changes', () => {
    const store = useWorkbenchStore.getState();
    store.setDraftPoint(1, 2);
    expect(useWorkbenchStore.getState().draftTarget).toBeNull();

    store.beginPicking('UAV-001', 'map2');
    store.setDraftPoint(20, 35);
    expect(useWorkbenchStore.getState()).toMatchObject({
      currentFrame: 'map2',
      selectedDeviceId: 'UAV-001',
      pickingDeviceId: 'UAV-001',
      draftTarget: {
        deviceId: 'UAV-001',
        frameId: 'map2',
        x: 20,
        y: 35,
        z: 0,
      },
      draftInvalidation: null,
    });

    const beforeInvalidPoint = useWorkbenchStore.getState();
    store.setDraftPoint(Number.NaN, 0);
    expect(useWorkbenchStore.getState().draftTarget).toBe(beforeInvalidPoint.draftTarget);

    store.setCurrentFrame('map2');
    expect(useWorkbenchStore.getState().draftTarget).not.toBeNull();
    store.setCurrentFrame('map1');
    expect(useWorkbenchStore.getState()).toMatchObject({
      draftTarget: null,
      pickingDeviceId: null,
      draftInvalidation: 'VIEW_CHANGED',
    });

    store.beginPicking('UAV-001', 'map2');
    store.setDraftPoint(20, 35);
    store.selectDevice('UAV-001');
    expect(useWorkbenchStore.getState().draftTarget).not.toBeNull();
    store.selectDevice('ROBOT-001');
    expect(useWorkbenchStore.getState()).toMatchObject({
      draftTarget: null,
      pickingDeviceId: null,
      draftInvalidation: 'DEVICE_CHANGED',
    });

    store.beginPicking('ROBOT-001', 'map1');
    store.setDraftPoint(12, 13);
    store.focusView('map1', 50, 60);
    expect(useWorkbenchStore.getState().draftTarget).not.toBeNull();
    store.focusView('map2', 7, 8);
    expect(useWorkbenchStore.getState()).toMatchObject({
      draftTarget: null,
      pickingDeviceId: null,
      draftInvalidation: 'VIEW_CHANGED',
    });
  });

  it('clears drafts on explicit cancel, invalidation, and connection loss', () => {
    const store = useWorkbenchStore.getState();
    store.beginPicking('UAV-001', 'map2');
    store.setDraftPoint(20, 35);
    store.clearDraft();
    expect(useWorkbenchStore.getState()).toMatchObject({
      pickingDeviceId: null,
      draftTarget: null,
      draftInvalidation: null,
    });

    store.invalidateDraft('STATE_INVALID');
    expect(useWorkbenchStore.getState().draftInvalidation).toBeNull();

    store.beginPicking('UAV-001', 'map2');
    store.setDraftPoint(20, 35);
    store.invalidateDraft('STATE_INVALID');
    expect(useWorkbenchStore.getState()).toMatchObject({
      pickingDeviceId: null,
      draftTarget: null,
      draftInvalidation: 'STATE_INVALID',
    });

    store.beginPicking('UAV-001', 'map2');
    store.setDraftPoint(20, 35);
    store.setConnectionStatus('unsynced');
    expect(useWorkbenchStore.getState()).toMatchObject({
      connectionStatus: 'unsynced',
      pickingDeviceId: null,
      draftTarget: null,
      draftInvalidation: 'CONNECTION_UNSYNCED',
    });

    store.clearDraft('CANCELLED');
    expect(useWorkbenchStore.getState().draftInvalidation).toBe('CANCELLED');
  });

  it('tracks move_to form input and immutable unknown-submission state', () => {
    const request: SubmitTaskRequest = {
      request_id: 'f4a82459-82ec-49ee-80ca-3ccf7fa98e2e',
      task_type: 'move_to',
      params: {
        device_id: 'UAV-001',
        target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
        speed_mps: 1,
      },
    };
    const store = useWorkbenchStore.getState();
    store.setMoveToSpeedInput('2.5');
    expect(useWorkbenchStore.getState().moveToSpeedInput).toBe('2.5');

    store.beginSubmission();
    expect(useWorkbenchStore.getState()).toMatchObject({
      submissionInFlight: true,
      submissionError: null,
    });
    store.setSubmissionError('task service busy');
    expect(useWorkbenchStore.getState()).toMatchObject({
      submissionInFlight: false,
      submissionError: 'task service busy',
    });

    store.setPendingSubmission(request, 'submission timeout');
    expect(useWorkbenchStore.getState().pendingSubmission).toBe(request);
    expect(useWorkbenchStore.getState().submissionError).toBe('submission timeout');
    store.finishSubmission();
    expect(useWorkbenchStore.getState()).toMatchObject({
      pendingSubmission: null,
      submissionError: null,
      submissionInFlight: false,
    });

    store.setPendingSubmission(request, 'still unknown');
    store.dismissPendingSubmission();
    expect(useWorkbenchStore.getState()).toMatchObject({
      pendingSubmission: null,
      submissionError: null,
    });

    store.setMoveToSpeedInput('3');
    store.beginSubmission();
    store.resetInteraction();
    expect(useWorkbenchStore.getState()).toMatchObject({
      detailKind: null,
      moveToSpeedInput: '1',
      submissionInFlight: false,
      submissionError: null,
      pendingSubmission: null,
    });
  });
});
