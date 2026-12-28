import type { KonvaEventObject } from 'konva/lib/Node';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Arrow, Circle, Group, Layer, Line, Stage, Text } from 'react-konva';

import type { ConnectionStatus } from '../api/socket';
import type { FrameGraph } from '../geometry/frameGraph';
import {
  extractTaskTarget,
  projectDevice,
  projectDevicesForScene,
  projectTrajectories,
} from '../geometry/scene';
import {
  computeVisibleGrid,
  fitViewport,
  isDragGesture,
  panBy,
  scaleBarForViewport,
  screenToWorld,
  worldToScreen,
  zoomAt,
  type ScreenPoint,
  type Viewport,
} from '../geometry/viewport';
import type { DeviceRecord } from '../state/deviceMerge';
import { useWorkbenchStore } from '../state/store';
import type { TaskRecord } from '../state/taskMerge';
import { useRafBatchedValue } from './useRafBatchedValue';

const DEVICE_COLORS = ['#38bdf8', '#34d399', '#fbbf24', '#f472b6', '#a78bfa'] as const;
const DRAG_THRESHOLD_PX = 3;
const FALLBACK_SIZE = { width: 960, height: 540 };

export interface MapCanvasProps {
  frameGraph: FrameGraph | null;
  framesError: boolean;
  currentFrame: string | null;
  devices: DeviceRecord[];
  selectedTask: TaskRecord | undefined;
  connectionStatus: ConnectionStatus;
  onSelectDevice: (deviceId: string) => void;
}

interface CanvasSize {
  width: number;
  height: number;
}

interface DragState {
  start: ScreenPoint;
  startViewport: Viewport;
  moved: boolean;
}

function pointerPosition(event: KonvaEventObject<MouseEvent | WheelEvent>): ScreenPoint | null {
  const position = event.target.getStage()?.getPointerPosition();
  if (position === null || position === undefined) {
    return null;
  }
  return { u: position.x, v: position.y };
}

function deviceColor(index: number): string {
  return DEVICE_COLORS[index % DEVICE_COLORS.length] ?? '#38bdf8';
}

export function MapCanvas({
  frameGraph,
  framesError,
  currentFrame,
  devices,
  selectedTask,
  connectionStatus,
  onSelectDevice,
}: MapCanvasProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState<CanvasSize>(FALLBACK_SIZE);
  const dragRef = useRef<DragState | null>(null);
  const suppressClickRef = useRef(false);

  const viewports = useWorkbenchStore((state) => state.viewports);
  const trajectory = useWorkbenchStore((state) => state.trajectory);
  const selectedDeviceId = useWorkbenchStore((state) => state.selectedDeviceId);
  const pickingDeviceId = useWorkbenchStore((state) => state.pickingDeviceId);
  const draftTarget = useWorkbenchStore((state) => state.draftTarget);
  const setViewport = useWorkbenchStore((state) => state.setViewport);
  const setDraftPoint = useWorkbenchStore((state) => state.setDraftPoint);
  const clearDraft = useWorkbenchStore((state) => state.clearDraft);

  useEffect(() => {
    const container = containerRef.current;
    if (container === null || typeof ResizeObserver === 'undefined') {
      return;
    }
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (entry === undefined) {
        return;
      }
      setSize({
        width: Math.max(1, entry.contentRect.width),
        height: Math.max(1, entry.contentRect.height),
      });
    });
    observer.observe(container);
    return () => observer.disconnect();
  }, []);

  const visiblePoints = useMemo(() => {
    if (frameGraph === null || currentFrame === null) {
      return [];
    }
    const points: { x: number; y: number }[] = [];
    for (const record of devices) {
      const projection = projectDevice(record, frameGraph, currentFrame);
      const displayed = projection.displayedPosition;
      if (projection.visible && displayed !== null) {
        points.push({ x: displayed.x, y: displayed.y });
      }
    }
    return points;
  }, [currentFrame, devices, frameGraph]);

  const fittedViewport = useMemo(
    () => fitViewport(visiblePoints, size.width, size.height, 48),
    [size.height, size.width, visiblePoints],
  );
  const storedViewport = currentFrame === null ? undefined : viewports[currentFrame];
  const viewport = storedViewport ?? fittedViewport;

  useEffect(() => {
    if (
      currentFrame !== null &&
      storedViewport === undefined &&
      visiblePoints.length > 0 &&
      frameGraph !== null
    ) {
      setViewport(currentFrame, fittedViewport);
    }
  }, [currentFrame, fittedViewport, frameGraph, setViewport, storedViewport, visiblePoints.length]);

  const sceneInput = useMemo(
    () => ({ devices, trajectory, draftTarget, selectedTask }),
    [devices, draftTarget, selectedTask, trajectory],
  );
  const displayedScene = useRafBatchedValue(sceneInput);

  const deviceScene = useMemo(
    () =>
      projectDevicesForScene(
        displayedScene.devices,
        frameGraph,
        currentFrame,
        viewport,
        size.width,
        size.height,
      ),
    [currentFrame, displayedScene.devices, frameGraph, size.height, size.width, viewport],
  );
  const deviceColorIndex = useMemo(() => {
    const index = new Map<string, number>();
    devices.forEach((record, position) => index.set(record.device_id, position));
    return index;
  }, [devices]);

  const trajectorySegments = useMemo(
    () =>
      projectTrajectories(
        displayedScene.trajectory,
        frameGraph,
        currentFrame,
        viewport,
        size.width,
        size.height,
      ),
    [currentFrame, displayedScene.trajectory, frameGraph, size.height, size.width, viewport],
  );

  const targetScreen = useMemo(() => {
    if (frameGraph === null || currentFrame === null || displayedScene.selectedTask === undefined) {
      return null;
    }
    const target = extractTaskTarget(displayedScene.selectedTask);
    if (target === null) {
      return null;
    }
    const transformed = frameGraph.transformPosition(target, currentFrame);
    return transformed === undefined
      ? null
      : worldToScreen({ x: transformed.x, y: transformed.y }, viewport, size.width, size.height);
  }, [currentFrame, displayedScene.selectedTask, frameGraph, size, viewport]);

  const draftScreen = useMemo(() => {
    if (frameGraph === null || currentFrame === null || displayedScene.draftTarget === null) {
      return null;
    }
    const transformed = frameGraph.transformPosition(
      {
        frame_id: displayedScene.draftTarget.frameId,
        x: displayedScene.draftTarget.x,
        y: displayedScene.draftTarget.y,
        z: displayedScene.draftTarget.z,
      },
      currentFrame,
    );
    return transformed === undefined
      ? null
      : worldToScreen({ x: transformed.x, y: transformed.y }, viewport, size.width, size.height);
  }, [currentFrame, displayedScene.draftTarget, frameGraph, size, viewport]);

  const grid = useMemo(
    () => computeVisibleGrid(viewport, size.width, size.height),
    [size.height, size.width, viewport],
  );
  const scaleBar = useMemo(() => scaleBarForViewport(viewport), [viewport]);
  const worldOrigin = worldToScreen({ x: 0, y: 0 }, viewport, size.width, size.height);
  const originVisible =
    worldOrigin.u >= 0 &&
    worldOrigin.u <= size.width &&
    worldOrigin.v >= 0 &&
    worldOrigin.v <= size.height;
  const stageReady = !framesError && frameGraph !== null && currentFrame !== null;

  const handleMouseDown = useCallback(
    (event: KonvaEventObject<MouseEvent>) => {
      const pointer = pointerPosition(event);
      if (pointer === null || !stageReady) {
        return;
      }
      suppressClickRef.current = false;
      dragRef.current = { start: pointer, startViewport: viewport, moved: false };
    },
    [stageReady, viewport],
  );

  const handleMouseMove = useCallback(
    (event: KonvaEventObject<MouseEvent>) => {
      const drag = dragRef.current;
      const pointer = pointerPosition(event);
      if (drag === null || pointer === null || currentFrame === null) {
        return;
      }
      if (isDragGesture(drag.start, pointer, DRAG_THRESHOLD_PX)) {
        drag.moved = true;
        suppressClickRef.current = true;
      }
      if (drag.moved) {
        setViewport(
          currentFrame,
          panBy(drag.startViewport, pointer.u - drag.start.u, pointer.v - drag.start.v),
        );
      }
    },
    [currentFrame, setViewport],
  );

  const handleMouseUp = useCallback(() => {
    dragRef.current = null;
  }, []);

  const handleWheel = useCallback(
    (event: KonvaEventObject<WheelEvent>) => {
      event.evt.preventDefault();
      const pointer = pointerPosition(event);
      if (pointer === null || currentFrame === null || !stageReady) {
        return;
      }
      const factor = Math.exp(-event.evt.deltaY * 0.0015);
      setViewport(currentFrame, zoomAt(viewport, pointer, factor, size.width, size.height));
    },
    [currentFrame, setViewport, size.height, size.width, stageReady, viewport],
  );

  const handleStageClick = useCallback(
    (event: KonvaEventObject<MouseEvent>) => {
      if (suppressClickRef.current) {
        suppressClickRef.current = false;
        return;
      }
      if (pickingDeviceId === null || currentFrame === null || !stageReady) {
        return;
      }
      const pointer = pointerPosition(event);
      if (pointer === null) {
        return;
      }
      const world = screenToWorld(pointer, viewport, size.width, size.height);
      setDraftPoint(world.x, world.y);
    },
    [currentFrame, pickingDeviceId, setDraftPoint, size.height, size.width, stageReady, viewport],
  );

  const handleDeviceClick = useCallback(
    (deviceId: string, event: KonvaEventObject<MouseEvent>) => {
      if (suppressClickRef.current) {
        suppressClickRef.current = false;
        return;
      }
      event.cancelBubble = true;
      onSelectDevice(deviceId);
    },
    [onSelectDevice],
  );

  const fitVisibleDevices = useCallback(() => {
    if (currentFrame === null || frameGraph === null) {
      return;
    }
    setViewport(currentFrame, fitViewport(visiblePoints, size.width, size.height, 48));
  }, [currentFrame, frameGraph, setViewport, size.height, size.width, visiblePoints]);

  const flatTrajectoryPoints = (segment: { screenPoints: ScreenPoint[] }): number[] =>
    segment.screenPoints.flatMap((point) => [point.u, point.v]);

  const statusMessage = framesError
    ? 'Frame 配置不可用，空间操作已关闭'
    : frameGraph === null || currentFrame === null
      ? '等待空间配置加载'
      : connectionStatus === 'unsynced'
        ? '连接未同步，空间操作暂停'
        : null;

  return (
    <section className="canvas-shell" aria-label="二维空间画布">
      <div className="canvas-surface" ref={containerRef}>
        <Stage
          width={size.width}
          height={size.height}
          onMouseDown={handleMouseDown}
          onMouseMove={handleMouseMove}
          onMouseUp={handleMouseUp}
          onWheel={handleWheel}
          onClick={handleStageClick}
        >
          <Layer listening={false}>
            {stageReady
              ? grid.verticalX.map((x) => {
                  const screen = worldToScreen({ x, y: 0 }, viewport, size.width, size.height);
                  return (
                    <Line
                      key={`grid-x-${x}`}
                      points={[screen.u, 0, screen.u, size.height]}
                      stroke="#22314a"
                      strokeWidth={1}
                    />
                  );
                })
              : null}
            {stageReady
              ? grid.horizontalY.map((y) => {
                  const screen = worldToScreen({ x: 0, y }, viewport, size.width, size.height);
                  return (
                    <Line
                      key={`grid-y-${y}`}
                      points={[0, screen.v, size.width, screen.v]}
                      stroke="#22314a"
                      strokeWidth={1}
                    />
                  );
                })
              : null}
            {stageReady && originVisible ? (
              <>
                <Line
                  points={[0, worldOrigin.v, size.width, worldOrigin.v]}
                  stroke="#7f1d1d"
                  strokeWidth={1.5}
                />
                <Line
                  points={[worldOrigin.u, 0, worldOrigin.u, size.height]}
                  stroke="#166534"
                  strokeWidth={1.5}
                />
              </>
            ) : null}
            {stageReady ? (
              <>
                <Line
                  points={[size.width - 52, size.height - 34, size.width - 20, size.height - 34]}
                  stroke="#f87171"
                  strokeWidth={2}
                />
                <Text
                  text="X"
                  x={size.width - 16}
                  y={size.height - 41}
                  fill="#f87171"
                  fontSize={12}
                />
                <Line
                  points={[size.width - 42, size.height - 38, size.width - 42, size.height - 68]}
                  stroke="#4ade80"
                  strokeWidth={2}
                />
                <Text
                  text="Y"
                  x={size.width - 50}
                  y={size.height - 84}
                  fill="#4ade80"
                  fontSize={12}
                />
              </>
            ) : null}
          </Layer>

          <Layer listening={false}>
            {trajectorySegments
              .filter((segment) => segment.screenPoints.length >= 2)
              .map((segment) => (
                <Line
                  key={`trajectory-${segment.deviceId}-${segment.segment}`}
                  points={flatTrajectoryPoints(segment)}
                  stroke={deviceColor(deviceColorIndex.get(segment.deviceId) ?? 0)}
                  strokeWidth={2}
                  opacity={0.78}
                  lineJoin="round"
                />
              ))}
          </Layer>

          <Layer>
            {targetScreen !== null ? (
              <Group x={targetScreen.u} y={targetScreen.v} listening={false}>
                <Line points={[-9, 0, 9, 0]} stroke="#fbbf24" strokeWidth={2} />
                <Line points={[0, -9, 0, 9]} stroke="#fbbf24" strokeWidth={2} />
                <Circle radius={5} stroke="#fbbf24" strokeWidth={2} />
                <Text text="任务目标" x={12} y={-20} fill="#fde68a" fontSize={12} />
              </Group>
            ) : null}
            {draftScreen !== null ? (
              <Group x={draftScreen.u} y={draftScreen.v} listening={false}>
                <Circle radius={8} stroke="#fb923c" strokeWidth={2} dash={[4, 3]} />
                <Line points={[-12, 0, 12, 0]} stroke="#fb923c" strokeWidth={1.5} />
                <Line points={[0, -12, 0, 12]} stroke="#fb923c" strokeWidth={1.5} />
                <Text text="预览目标" x={12} y={8} fill="#fdba74" fontSize={12} />
              </Group>
            ) : null}
            {deviceScene.map((entry) => {
              if (entry.projection.visible !== true || entry.screen === null) {
                return null;
              }
              const record = displayedScene.devices.find(
                (candidate) => candidate.device_id === entry.projection.deviceId,
              );
              const color = deviceColor(deviceColorIndex.get(entry.projection.deviceId) ?? 0);
              const selected = entry.projection.deviceId === selectedDeviceId;
              const arrow = entry.projection.arrowHidden
                ? null
                : (() => {
                    const radians = ((entry.projection.screenYawDeg ?? 0) * Math.PI) / 180;
                    return (
                      <Arrow
                        points={[0, 0, Math.cos(radians) * 26, Math.sin(radians) * 26]}
                        pointerLength={7}
                        pointerWidth={6}
                        fill={color}
                        stroke={color}
                        strokeWidth={2}
                      />
                    );
                  })();
              return (
                <Group
                  key={entry.projection.deviceId}
                  x={entry.screen.u}
                  y={entry.screen.v}
                  onClick={(event) => handleDeviceClick(entry.projection.deviceId, event)}
                >
                  <Circle
                    radius={selected ? 12 : 10}
                    fill={color}
                    stroke={selected ? '#f8fafc' : '#0b1220'}
                    strokeWidth={2}
                  />
                  {arrow}
                  <Text
                    text={record?.description?.name ?? entry.projection.deviceId}
                    x={14}
                    y={-24}
                    fill="#e2e8f0"
                    fontSize={12}
                  />
                </Group>
              );
            })}
          </Layer>

          <Layer listening={false}>
            {stageReady ? (
              <>
                <Line
                  points={[24, size.height - 24, 24 + scaleBar.pixels, size.height - 24]}
                  stroke="#e2e8f0"
                  strokeWidth={2}
                />
                <Line
                  points={[24, size.height - 28, 24, size.height - 20]}
                  stroke="#e2e8f0"
                  strokeWidth={2}
                />
                <Line
                  points={[
                    24 + scaleBar.pixels,
                    size.height - 28,
                    24 + scaleBar.pixels,
                    size.height - 20,
                  ]}
                  stroke="#e2e8f0"
                  strokeWidth={2}
                />
                <Text
                  text={`${scaleBar.distanceMeters} m`}
                  x={24}
                  y={size.height - 48}
                  fill="#e2e8f0"
                  fontSize={12}
                />
              </>
            ) : null}
          </Layer>
        </Stage>

        <div className="canvas-toolbar">
          <button type="button" onClick={fitVisibleDevices} disabled={!stageReady}>
            显示全部
          </button>
          {pickingDeviceId !== null || draftTarget !== null ? (
            <button type="button" onClick={() => clearDraft('CANCELLED')}>
              取消选点
            </button>
          ) : null}
          <span className="canvas-readout">
            {currentFrame === null
              ? 'Frame 未加载'
              : `${currentFrame} · ${viewport.scale.toFixed(2)} px/m`}
          </span>
        </div>

        {pickingDeviceId !== null ? (
          <div className="canvas-picking-hint">
            点击画布在 {currentFrame ?? ''} 选择目标点（z=0），按 Esc 取消
          </div>
        ) : null}
        {draftTarget !== null ? (
          <div className="canvas-draft-chip">
            预览 {draftTarget.frameId} ({draftTarget.x.toFixed(2)}, {draftTarget.y.toFixed(2)},
            0.00) m
          </div>
        ) : null}
        {statusMessage !== null ? (
          <div className="canvas-status" role="status">
            {statusMessage}
          </div>
        ) : null}
      </div>
    </section>
  );
}
