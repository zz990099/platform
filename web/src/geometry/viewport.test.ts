import { describe, expect, it } from 'vitest';

import {
  clampViewportScale,
  computeVisibleGrid,
  createViewport,
  fitViewport,
  gridStepForScale,
  isDragGesture,
  panBy,
  scaleBarForViewport,
  screenToWorld,
  worldToScreen,
  zoomAt,
} from './viewport';

describe('viewport world and CSS pixel mapping', () => {
  it('maps Y upward and round-trips without using device pixel ratio', () => {
    const viewport = createViewport(10, 20, 5);
    const screen = worldToScreen({ x: 13, y: 25 }, viewport, 800, 600);
    expect(screen.u).toBeCloseTo(415, 9);
    expect(screen.v).toBeCloseTo(275, 9);
    expect(screenToWorld(screen, viewport, 800, 600)).toEqual({ x: 13, y: 25 });

    const previousDpr = window.devicePixelRatio;
    Object.defineProperty(window, 'devicePixelRatio', { configurable: true, value: 3 });
    expect(worldToScreen({ x: 13, y: 25 }, viewport, 800, 600)).toEqual(screen);
    Object.defineProperty(window, 'devicePixelRatio', {
      configurable: true,
      value: previousDpr,
    });
  });

  it('keeps the world point under the cursor fixed while zooming', () => {
    const viewport = createViewport(5, 8, 4);
    const cursor = { u: 548, v: 221 };
    const before = screenToWorld(cursor, viewport, 800, 600);
    const zoomed = zoomAt(viewport, cursor, 2.5, 800, 600, 1, 100);
    expect(zoomed.scale).toBe(10);
    const after = screenToWorld(cursor, zoomed, 800, 600);
    expect(after.x).toBeCloseTo(before.x, 9);
    expect(after.y).toBeCloseTo(before.y, 9);

    expect(zoomAt(viewport, cursor, Number.NaN, 800, 600)).toBe(viewport);
    expect(zoomAt(viewport, cursor, -1, 800, 600)).toBe(viewport);
    expect(zoomAt({ ...viewport, scale: 100 }, cursor, 2, 800, 600, 1, 100)).toEqual({
      ...viewport,
      scale: 100,
    });
  });

  it('round-trips through repeated zoom and pan operations within half a CSS pixel', () => {
    const world = { x: 42.25, y: -17.75 };
    let viewport = createViewport();
    viewport = zoomAt(viewport, { u: 400, v: 300 }, 1.2, 800, 600);
    viewport = panBy(viewport, 120, -45);
    viewport = zoomAt(viewport, { u: 250, v: 170 }, 1.7, 800, 600);
    viewport = panBy(viewport, -80, 60);
    viewport = zoomAt(viewport, { u: 620, v: 480 }, 0.8, 800, 600);

    const screen = worldToScreen(world, viewport, 800, 600);
    const recoveredWorld = screenToWorld(screen, viewport, 800, 600);
    const recoveredScreen = worldToScreen(recoveredWorld, viewport, 800, 600);
    expect(Math.hypot(recoveredScreen.u - screen.u, recoveredScreen.v - screen.v)).toBeLessThan(
      0.5,
    );
    expect(recoveredWorld.x).toBeCloseTo(world.x, 9);
    expect(recoveredWorld.y).toBeCloseTo(world.y, 9);
  });

  it('pans content with the pointer and preserves centering after resize', () => {
    const viewport = createViewport(0, 0, 4);
    const panned = panBy(viewport, 100, 50);
    expect(panned.centerX).toBeCloseTo(-25, 9);
    expect(panned.centerY).toBeCloseTo(12.5, 9);

    const screenBefore = worldToScreen({ x: 0, y: 0 }, viewport, 800, 600);
    expect(screenBefore).toEqual({ u: 400, v: 300 });
    const screenAfter = worldToScreen({ x: 0, y: 0 }, viewport, 1280, 720);
    expect(screenAfter).toEqual({ u: 640, v: 360 });
    expect(viewport.scale).toBe(4);
  });

  it('detects drags beyond the CSS pixel threshold', () => {
    expect(isDragGesture({ u: 0, v: 0 }, { u: 3, v: 0 })).toBe(false);
    expect(isDragGesture({ u: 0, v: 0 }, { u: 3.1, v: 0 })).toBe(true);
    expect(isDragGesture({ u: 0, v: 0 }, { u: 2, v: 2 })).toBe(false);
  });
});

describe('viewport fitting, grid, and scale bar', () => {
  it('fits visible points inside padded bounds and handles empty or single points', () => {
    const points = [
      { x: 10, y: 10 },
      { x: 95, y: 30 },
    ];
    const viewport = fitViewport(points, 960, 540, 64);
    for (const point of points) {
      const screen = worldToScreen(point, viewport, 960, 540);
      expect(screen.u).toBeGreaterThanOrEqual(64 - 1e-6);
      expect(screen.u).toBeLessThanOrEqual(960 - 64 + 1e-6);
      expect(screen.v).toBeGreaterThanOrEqual(64 - 1e-6);
      expect(screen.v).toBeLessThanOrEqual(540 - 64 + 1e-6);
    }
    expect(fitViewport([], 960, 540)).toEqual(createViewport());

    const single = fitViewport([{ x: 20, y: 30 }], 960, 540);
    expect(single.centerX).toBe(20);
    expect(single.centerY).toBe(30);
    expect(single.scale).toBeGreaterThan(0);
  });

  it('chooses readable grid steps and scale bar distances', () => {
    expect(gridStepForScale(4, 80)).toBe(20);
    expect(scaleBarForViewport(createViewport(0, 0, 4), 100)).toEqual({
      distanceMeters: 20,
      pixels: 80,
    });
    expect(scaleBarForViewport(createViewport(0, 0, 10), 100)).toEqual({
      distanceMeters: 10,
      pixels: 100,
    });
    expect(clampViewportScale(Number.NaN)).toBe(4);
    expect(clampViewportScale(0, 0.1, 10)).toBe(0.1);

    const grid = computeVisibleGrid(createViewport(0, 0, 4), 800, 600);
    expect(grid.step).toBe(20);
    expect(grid.verticalX[0]).toBe(-100);
    expect(grid.verticalX.at(-1)).toBe(100);
    expect(grid.horizontalY[0]).toBe(-60);
    expect(grid.horizontalY.at(-1)).toBe(60);
  });
});
