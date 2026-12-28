import { beforeEach, describe, expect, it } from 'vitest';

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
});
