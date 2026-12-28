import { create } from 'zustand';

import type { ConnectionStatus } from '../api/socket';
import type { DeviceState, SubmitTaskRequest } from '../api/types';
import type { DraftInvalidationCode } from '../geometry/scene';
import { createViewport, type Viewport } from '../geometry/viewport';
import {
  appendTrajectoryObservation,
  breakTrajectory,
  createTrajectoryState,
  type TrajectoryState,
} from './trajectory';

export interface TargetDraft {
  deviceId: string;
  frameId: string;
  x: number;
  y: number;
  z: 0;
}

export type DetailKind = 'device' | 'task' | null;

export interface WorkbenchStore {
  connectionStatus: ConnectionStatus;
  currentFrame: string | null;
  viewports: Record<string, Viewport>;
  detailKind: DetailKind;
  selectedDeviceId: string | null;
  selectedTaskId: string | null;
  unavailableTaskId: string | null;
  pickingDeviceId: string | null;
  draftTarget: TargetDraft | null;
  draftInvalidation: DraftInvalidationCode | null;
  moveToSpeedInput: string;
  submissionInFlight: boolean;
  submissionError: string | null;
  pendingSubmission: SubmitTaskRequest | null;
  trajectory: TrajectoryState;
  setConnectionStatus: (status: ConnectionStatus) => void;
  setCurrentFrame: (frameId: string | null) => void;
  setViewport: (frameId: string, viewport: Viewport) => void;
  focusView: (frameId: string, x: number, y: number) => void;
  selectDevice: (deviceId: string | null) => void;
  selectTask: (taskId: string | null) => void;
  markTaskUnavailable: (taskId: string) => void;
  beginPicking: (deviceId: string, frameId: string) => void;
  setDraftPoint: (x: number, y: number) => void;
  clearDraft: (code?: DraftInvalidationCode) => void;
  invalidateDraft: (code: DraftInvalidationCode) => void;
  setMoveToSpeedInput: (value: string) => void;
  beginSubmission: () => void;
  finishSubmission: () => void;
  setSubmissionError: (message: string | null) => void;
  setPendingSubmission: (request: SubmitTaskRequest, message: string) => void;
  dismissPendingSubmission: () => void;
  recordTrajectory: (deviceId: string, state: DeviceState | null) => void;
  resetInteraction: () => void;
}

function hasActiveDraft(state: WorkbenchStore): boolean {
  return state.draftTarget !== null || state.pickingDeviceId !== null;
}

function clearedDraft(
  code: DraftInvalidationCode | null,
): Pick<WorkbenchStore, 'pickingDeviceId' | 'draftTarget' | 'draftInvalidation'> {
  return {
    pickingDeviceId: null,
    draftTarget: null,
    draftInvalidation: code,
  };
}

export const useWorkbenchStore = create<WorkbenchStore>((set) => ({
  connectionStatus: 'connecting',
  currentFrame: null,
  viewports: {},
  detailKind: null,
  selectedDeviceId: null,
  selectedTaskId: null,
  unavailableTaskId: null,
  pickingDeviceId: null,
  draftTarget: null,
  draftInvalidation: null,
  moveToSpeedInput: '1',
  submissionInFlight: false,
  submissionError: null,
  pendingSubmission: null,
  trajectory: createTrajectoryState(),
  setConnectionStatus(status) {
    set((state) => {
      let trajectory = state.trajectory;
      if (status === 'unsynced' && state.connectionStatus !== 'unsynced') {
        for (const deviceId of Object.keys(trajectory.devices)) {
          trajectory = breakTrajectory(trajectory, deviceId);
        }
      }
      return {
        connectionStatus: status,
        trajectory,
        ...(status === 'unsynced' && hasActiveDraft(state)
          ? clearedDraft('CONNECTION_UNSYNCED')
          : {}),
      };
    });
  },
  setCurrentFrame(frameId) {
    set((state) => {
      const activeFrame = state.draftTarget?.frameId ?? state.currentFrame;
      const invalid = hasActiveDraft(state) && frameId !== activeFrame;
      return {
        currentFrame: frameId,
        ...(invalid ? clearedDraft('VIEW_CHANGED') : {}),
      };
    });
  },
  setViewport(frameId, viewport) {
    set((state) => ({
      viewports: {
        ...state.viewports,
        [frameId]: viewport,
      },
    }));
  },
  focusView(frameId, x, y) {
    set((state) => {
      const invalid =
        hasActiveDraft(state) &&
        (state.currentFrame !== frameId || state.draftTarget?.frameId !== frameId);
      const viewport = state.viewports[frameId] ?? createViewport(x, y);
      return {
        currentFrame: frameId,
        viewports: {
          ...state.viewports,
          [frameId]: {
            ...viewport,
            centerX: x,
            centerY: y,
          },
        },
        ...(invalid ? clearedDraft('VIEW_CHANGED') : {}),
      };
    });
  },
  selectDevice(deviceId) {
    set((state) => {
      const activeDevice = state.draftTarget?.deviceId ?? state.pickingDeviceId;
      const invalid = activeDevice !== null && activeDevice !== deviceId;
      return {
        selectedDeviceId: deviceId,
        detailKind: deviceId === null ? (state.selectedTaskId === null ? null : 'task') : 'device',
        ...(invalid ? clearedDraft('DEVICE_CHANGED') : {}),
      };
    });
  },
  selectTask(taskId) {
    set((state) => ({
      selectedTaskId: taskId,
      unavailableTaskId: null,
      detailKind: taskId === null ? (state.selectedDeviceId === null ? null : 'device') : 'task',
    }));
  },
  markTaskUnavailable(taskId) {
    set((state) => {
      const selected = state.selectedTaskId === taskId;
      return {
        unavailableTaskId: taskId,
        selectedTaskId: selected ? null : state.selectedTaskId,
        detailKind:
          selected && state.detailKind === 'task'
            ? state.selectedDeviceId === null
              ? null
              : 'device'
            : state.detailKind,
      };
    });
  },
  beginPicking(deviceId, frameId) {
    set({
      currentFrame: frameId,
      detailKind: 'device',
      selectedDeviceId: deviceId,
      pickingDeviceId: deviceId,
      draftTarget: null,
      draftInvalidation: null,
    });
  },
  setDraftPoint(x, y) {
    set((state) => {
      if (state.pickingDeviceId === null || state.currentFrame === null) {
        return state;
      }
      if (!Number.isFinite(x) || !Number.isFinite(y)) {
        return state;
      }
      return {
        draftTarget: {
          deviceId: state.pickingDeviceId,
          frameId: state.currentFrame,
          x,
          y,
          z: 0,
        },
        draftInvalidation: null,
      };
    });
  },
  clearDraft(code) {
    set(clearedDraft(code ?? null));
  },
  invalidateDraft(code) {
    set((state) => (hasActiveDraft(state) ? clearedDraft(code) : {}));
  },
  setMoveToSpeedInput(value) {
    set({ moveToSpeedInput: value });
  },
  beginSubmission() {
    set({ submissionInFlight: true, submissionError: null });
  },
  finishSubmission() {
    set({
      submissionInFlight: false,
      submissionError: null,
      pendingSubmission: null,
    });
  },
  setSubmissionError(message) {
    set({ submissionInFlight: false, submissionError: message });
  },
  setPendingSubmission(request, message) {
    set({
      submissionInFlight: false,
      submissionError: message,
      pendingSubmission: request,
    });
  },
  dismissPendingSubmission() {
    set({ pendingSubmission: null, submissionError: null });
  },
  recordTrajectory(deviceId, state) {
    set((current) => ({
      trajectory: appendTrajectoryObservation(current.trajectory, deviceId, state),
    }));
  },
  resetInteraction() {
    set({
      connectionStatus: 'connecting',
      currentFrame: null,
      viewports: {},
      detailKind: null,
      selectedDeviceId: null,
      selectedTaskId: null,
      unavailableTaskId: null,
      pickingDeviceId: null,
      draftTarget: null,
      draftInvalidation: null,
      moveToSpeedInput: '1',
      submissionInFlight: false,
      submissionError: null,
      pendingSubmission: null,
      trajectory: createTrajectoryState(),
    });
  },
}));
