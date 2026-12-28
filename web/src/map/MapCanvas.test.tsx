import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { DeviceRecord } from '../state/deviceMerge';
import { useWorkbenchStore } from '../state/store';
import type { TaskRecord } from '../state/taskMerge';
import { createTrajectoryState, appendTrajectoryObservation } from '../state/trajectory';
import { finishedTaskFixture, makeDeviceState } from '../test/fixtures';
import {
  geometryFixtures,
  quaternionFromPitchDegrees,
  quaternionFromYawDegrees,
} from '../test/geometryFixtures';
import { FrameGraph } from '../geometry/frameGraph';
import { MapCanvas } from './MapCanvas';

const konvaMock = vi.hoisted(() => ({
  stageProps: null as Record<string, unknown> | null,
  groups: [] as Record<string, unknown>[],
}));

vi.mock('react-konva', async () => {
  const React = await import('react');
  return {
    Stage: (props: Record<string, unknown>) => {
      konvaMock.stageProps = props;
      return React.createElement('div', { 'data-testid': 'stage' }, props.children as ReactNode);
    },
    Layer: (props: Record<string, unknown>) =>
      React.createElement('div', null, props.children as ReactNode),
    Group: (props: Record<string, unknown>) => {
      konvaMock.groups.push(props);
      return React.createElement('div', null, props.children as ReactNode);
    },
    Text: () => null,
    Circle: () => null,
    Line: () => null,
    Arrow: () => null,
  };
});

function deviceRecord(device: (typeof geometryFixtures.devices)[number]): DeviceRecord {
  return {
    device_id: device.device_id,
    description: {
      device_id: device.device_id,
      name: device.device_id,
      device_type: 'mock',
      adapter_name: 'mock',
      supported_actions: ['navigation/navigate'],
      supported_services: [],
      supported_events: [],
    },
    state: {
      device_id: device.device_id,
      connected: true,
      observed_at: '2026-12-26T10:00:00Z',
      pose: {
        position: {
          local: {
            frame_id: device.source_frame,
            ...device.position,
          },
        },
        orientation: quaternionFromYawDegrees(device.yaw_deg),
      },
    },
    lastKnownPose: null,
    stateError: null,
    stateStale: false,
    resource: { status: 'FREE' },
    resourceError: null,
    resourceStale: false,
    frameConflict: false,
    needsCatalogRefresh: false,
    needsStateRequery: false,
  };
}

function konvaEvent(u: number, v: number, deltaY = 0) {
  return {
    evt: { preventDefault: vi.fn(), deltaY },
    target: {
      getStage: () => ({
        getPointerPosition: () => ({ x: u, y: v }),
      }),
    },
    cancelBubble: false,
  };
}

function setupStore() {
  const trajectory = appendTrajectoryObservation(
    createTrajectoryState(),
    'UAV-001',
    makeDeviceState({
      device_id: 'UAV-001',
      observed_at: '2026-12-26T10:00:01Z',
      pose: {
        position: { local: { frame_id: 'map2', x: 0, y: 0, z: 0.5 } },
        orientation: { x: 0, y: 0, z: 0, w: 1 },
      },
    }),
  );
  useWorkbenchStore.setState({
    connectionStatus: 'synced',
    currentFrame: 'map2',
    viewports: { map2: { centerX: 0, centerY: 0, scale: 4 } },
    selectedDeviceId: 'UAV-001',
    pickingDeviceId: 'UAV-001',
    draftTarget: null,
    draftInvalidation: null,
    trajectory,
  });
}

function renderCanvas(overrides: Partial<Parameters<typeof MapCanvas>[0]> = {}) {
  const graph = FrameGraph.fromGateway(geometryFixtures.base_gateway);
  const uav = deviceRecord(geometryFixtures.devices[1]!);
  const vertical: DeviceRecord = {
    ...uav,
    device_id: 'UAV-VERTICAL',
    state: {
      device_id: 'UAV-VERTICAL',
      connected: true,
      observed_at: '2026-12-26T10:00:00Z',
      pose: {
        position: { local: { frame_id: 'map2', x: 5, y: 2, z: 0 } },
        orientation: quaternionFromPitchDegrees(90),
      },
    },
  };
  const dog = deviceRecord(geometryFixtures.devices[2]!);
  const task: TaskRecord = {
    summary: finishedTaskFixture.summary,
    params: {
      target: { local: { frame_id: 'map2', x: 20, y: 35, z: 0 } },
    },
    paramsError: null,
    result: null,
    resultError: null,
    detailRevision: finishedTaskFixture.summary.revision,
    detailStale: false,
  };
  const onSelectDevice = vi.fn();
  const rendered = render(
    <MapCanvas
      frameGraph={graph}
      framesError={false}
      currentFrame="map2"
      devices={[uav, vertical, dog]}
      selectedTask={task}
      connectionStatus="synced"
      onSelectDevice={onSelectDevice}
      {...overrides}
    />,
  );
  return { ...rendered, onSelectDevice };
}

beforeEach(() => {
  konvaMock.stageProps = null;
  konvaMock.groups = [];
  useWorkbenchStore.getState().resetInteraction();
  setupStore();
});

describe('MapCanvas pointer interaction', () => {
  it('zooms around the pointer, pans without selecting, then picks the preserved world point', async () => {
    renderCanvas();
    await waitFor(() => expect(konvaMock.stageProps?.width).toBe(960));
    const initialStage = konvaMock.stageProps;
    if (initialStage === null) {
      throw new Error('stage props missing');
    }

    const wheel = konvaEvent(480, 270, -100);
    act(() => {
      (initialStage['onWheel'] as (event: unknown) => void)(wheel);
    });
    expect(wheel.evt.preventDefault).toHaveBeenCalled();
    expect(useWorkbenchStore.getState().viewports['map2']?.scale).toBeGreaterThan(4);

    act(() => {
      useWorkbenchStore.getState().setViewport('map2', {
        centerX: 0,
        centerY: 0,
        scale: 4,
      });
    });
    await waitFor(() => expect(konvaMock.stageProps?.onMouseDown).toBeTypeOf('function'));
    const stage = konvaMock.stageProps!;
    act(() => {
      (stage['onMouseDown'] as (event: unknown) => void)(konvaEvent(480, 270));
      (stage['onMouseMove'] as (event: unknown) => void)(konvaEvent(580, 320));
      (stage['onMouseUp'] as () => void)();
      (stage['onClick'] as (event: unknown) => void)(konvaEvent(580, 320));
    });
    expect(useWorkbenchStore.getState().draftTarget).toBeNull();
    expect(useWorkbenchStore.getState().viewports['map2']).toMatchObject({
      centerX: -25,
      centerY: 12.5,
      scale: 4,
    });

    const afterPan = konvaMock.stageProps!;
    act(() => {
      (afterPan['onMouseDown'] as (event: unknown) => void)(konvaEvent(580, 320));
      (afterPan['onMouseUp'] as () => void)();
      (afterPan['onClick'] as (event: unknown) => void)(konvaEvent(580, 320));
    });
    expect(useWorkbenchStore.getState().draftTarget).toMatchObject({
      frameId: 'map2',
      x: 0,
      y: 0,
      z: 0,
    });

    fireEvent.click(screen.getByRole('button', { name: '取消选点' }));
    expect(useWorkbenchStore.getState().draftTarget).toBeNull();
    expect(useWorkbenchStore.getState().draftInvalidation).toBe('CANCELLED');
  });

  it('suppresses device selection after a drag and selects on a clean click', () => {
    const { onSelectDevice } = renderCanvas();
    const stage = konvaMock.stageProps!;
    const deviceGroup = konvaMock.groups.find((group) => typeof group['onClick'] === 'function');
    if (deviceGroup === undefined) {
      throw new Error('device group missing');
    }
    act(() => {
      (stage['onMouseDown'] as (event: unknown) => void)(konvaEvent(480, 270));
      (stage['onMouseMove'] as (event: unknown) => void)(konvaEvent(540, 310));
      (stage['onMouseUp'] as () => void)();
      (deviceGroup['onClick'] as (event: unknown) => void)({ cancelBubble: false });
    });
    expect(onSelectDevice).not.toHaveBeenCalled();

    act(() => {
      (stage['onMouseDown'] as (event: unknown) => void)(konvaEvent(480, 270));
      (stage['onMouseUp'] as () => void)();
      (deviceGroup['onClick'] as (event: unknown) => void)({ cancelBubble: false });
    });
    expect(onSelectDevice).toHaveBeenCalledWith('UAV-001');

    fireEvent.click(screen.getByRole('button', { name: '显示全部' }));
    expect(useWorkbenchStore.getState().viewports['map2']?.scale).toBeGreaterThan(0);
  });

  it('ignores picking when Konva emits click before mouseup and allows the next clean click', async () => {
    renderCanvas();
    const stage = konvaMock.stageProps!;
    act(() => {
      (stage['onMouseDown'] as (event: unknown) => void)(konvaEvent(480, 270));
      (stage['onMouseMove'] as (event: unknown) => void)(konvaEvent(560, 310));
      (stage['onClick'] as (event: unknown) => void)(konvaEvent(560, 310));
      (stage['onMouseUp'] as () => void)();
    });
    expect(useWorkbenchStore.getState().draftTarget).toBeNull();

    await Promise.resolve();
    act(() => {
      (stage['onMouseDown'] as (event: unknown) => void)(konvaEvent(480, 270));
      (stage['onClick'] as (event: unknown) => void)(konvaEvent(480, 270));
      (stage['onMouseUp'] as () => void)();
    });
    expect(useWorkbenchStore.getState().draftTarget).not.toBeNull();
  });
});

describe('MapCanvas availability states', () => {
  it('shows distinct messages and disables spatial controls without a valid graph', () => {
    const { rerender } = renderCanvas({
      frameGraph: null,
      framesError: true,
    });
    expect(screen.getByText('Frame 配置不可用，空间操作已关闭')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '显示全部' })).toBeDisabled();

    rerender(
      <MapCanvas
        frameGraph={null}
        framesError={false}
        currentFrame={null}
        devices={[]}
        selectedTask={undefined}
        connectionStatus="connecting"
        onSelectDevice={vi.fn()}
      />,
    );
    expect(screen.getByText('等待空间配置加载')).toBeInTheDocument();

    rerender(
      <MapCanvas
        frameGraph={FrameGraph.fromGateway(geometryFixtures.base_gateway)}
        framesError={false}
        currentFrame="map2"
        devices={[]}
        selectedTask={undefined}
        connectionStatus="unsynced"
        onSelectDevice={vi.fn()}
      />,
    );
    expect(screen.getByText('连接未同步，空间操作暂停')).toBeInTheDocument();

    const stage = konvaMock.stageProps;
    if (stage === null) {
      throw new Error('stage props missing');
    }
    act(() => {
      (stage['onMouseDown'] as (event: unknown) => void)({
        target: { getStage: () => ({ getPointerPosition: () => null }) },
      });
      (stage['onWheel'] as (event: unknown) => void)({
        evt: { preventDefault: vi.fn(), deltaY: 0 },
        target: { getStage: () => ({ getPointerPosition: () => null }) },
      });
    });
  });
});
