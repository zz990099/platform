import { create } from 'zustand';

import type { ConnectionStatus } from '../api/socket';
import type { DeviceState } from '../api/types';
import {
  appendTrajectoryObservation,
  createTrajectoryState,
  type TrajectoryState,
} from './trajectory';

export interface WorkbenchStore {
  connectionStatus: ConnectionStatus;
  selectedDeviceId: string | null;
  selectedTaskId: string | null;
  unavailableTaskId: string | null;
  trajectory: TrajectoryState;
  setConnectionStatus: (status: ConnectionStatus) => void;
  selectDevice: (deviceId: string | null) => void;
  selectTask: (taskId: string | null) => void;
  markTaskUnavailable: (taskId: string) => void;
  recordTrajectory: (deviceId: string, state: DeviceState | null) => void;
  resetInteraction: () => void;
}

export const useWorkbenchStore = create<WorkbenchStore>((set) => ({
  connectionStatus: 'connecting',
  selectedDeviceId: null,
  selectedTaskId: null,
  unavailableTaskId: null,
  trajectory: createTrajectoryState(),
  setConnectionStatus(status) {
    set({ connectionStatus: status });
  },
  selectDevice(deviceId) {
    set({ selectedDeviceId: deviceId });
  },
  selectTask(taskId) {
    set({ selectedTaskId: taskId, unavailableTaskId: null });
  },
  markTaskUnavailable(taskId) {
    set((state) => ({
      unavailableTaskId: taskId,
      selectedTaskId: state.selectedTaskId === taskId ? null : state.selectedTaskId,
    }));
  },
  recordTrajectory(deviceId, state) {
    set((current) => ({
      trajectory: appendTrajectoryObservation(current.trajectory, deviceId, state),
    }));
  },
  resetInteraction() {
    set({
      connectionStatus: 'connecting',
      selectedDeviceId: null,
      selectedTaskId: null,
      unavailableTaskId: null,
      trajectory: createTrajectoryState(),
    });
  },
}));
