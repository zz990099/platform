export interface Viewport {
  readonly centerX: number;
  readonly centerY: number;
  readonly scale: number;
}

export interface WorldPoint {
  readonly x: number;
  readonly y: number;
}

export interface ScreenPoint {
  readonly u: number;
  readonly v: number;
}

export const MIN_VIEWPORT_SCALE = 1e-3;
export const MAX_VIEWPORT_SCALE = 1e5;
export const DEFAULT_VIEWPORT_SCALE = 4;
export const DEFAULT_DRAG_THRESHOLD_PX = 3;

function clamp(value: number, minimum: number, maximum: number): number {
  return Math.min(maximum, Math.max(minimum, value));
}

export function clampViewportScale(
  scale: number,
  minimum = MIN_VIEWPORT_SCALE,
  maximum = MAX_VIEWPORT_SCALE,
): number {
  return clamp(Number.isFinite(scale) ? scale : DEFAULT_VIEWPORT_SCALE, minimum, maximum);
}

export function createViewport(centerX = 0, centerY = 0, scale = DEFAULT_VIEWPORT_SCALE): Viewport {
  return { centerX, centerY, scale: clampViewportScale(scale) };
}

export function worldToScreen(
  point: WorldPoint,
  viewport: Viewport,
  width: number,
  height: number,
): ScreenPoint {
  return {
    u: width / 2 + viewport.scale * (point.x - viewport.centerX),
    v: height / 2 - viewport.scale * (point.y - viewport.centerY),
  };
}

export function screenToWorld(
  point: ScreenPoint,
  viewport: Viewport,
  width: number,
  height: number,
): WorldPoint {
  return {
    x: viewport.centerX + (point.u - width / 2) / viewport.scale,
    y: viewport.centerY - (point.v - height / 2) / viewport.scale,
  };
}

export function zoomAt(
  viewport: Viewport,
  cursor: ScreenPoint,
  factor: number,
  width: number,
  height: number,
  minimumScale = MIN_VIEWPORT_SCALE,
  maximumScale = MAX_VIEWPORT_SCALE,
): Viewport {
  if (!Number.isFinite(factor) || factor <= 0) {
    return viewport;
  }
  const world = screenToWorld(cursor, viewport, width, height);
  const scale = clampViewportScale(viewport.scale * factor, minimumScale, maximumScale);
  if (scale === viewport.scale) {
    return viewport;
  }
  return {
    centerX: world.x - (cursor.u - width / 2) / scale,
    centerY: world.y + (cursor.v - height / 2) / scale,
    scale,
  };
}

export function panBy(viewport: Viewport, deltaU: number, deltaV: number): Viewport {
  return {
    ...viewport,
    centerX: viewport.centerX - deltaU / viewport.scale,
    centerY: viewport.centerY + deltaV / viewport.scale,
  };
}

export function isDragGesture(
  start: ScreenPoint,
  current: ScreenPoint,
  thresholdPx = DEFAULT_DRAG_THRESHOLD_PX,
): boolean {
  return Math.hypot(current.u - start.u, current.v - start.v) > thresholdPx;
}

export function fitViewport(
  points: readonly WorldPoint[],
  width: number,
  height: number,
  paddingPx = 64,
  maximumScale = 200,
): Viewport {
  const safeWidth = Math.max(1, width);
  const safeHeight = Math.max(1, height);
  if (points.length === 0) {
    return createViewport();
  }

  let minX = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;
  for (const point of points) {
    minX = Math.min(minX, point.x);
    maxX = Math.max(maxX, point.x);
    minY = Math.min(minY, point.y);
    maxY = Math.max(maxY, point.y);
  }

  const centerX = (minX + maxX) / 2;
  const centerY = (minY + maxY) / 2;
  const usableWidth = Math.max(1, safeWidth - paddingPx * 2);
  const usableHeight = Math.max(1, safeHeight - paddingPx * 2);
  const spanX = maxX - minX;
  const spanY = maxY - minY;
  if (spanX === 0 && spanY === 0) {
    const singlePointScale = clamp(
      Math.min(usableWidth, usableHeight) / 10,
      DEFAULT_VIEWPORT_SCALE,
      50,
    );
    return createViewport(centerX, centerY, singlePointScale);
  }

  const horizontalScale = spanX === 0 ? maximumScale : usableWidth / spanX;
  const verticalScale = spanY === 0 ? maximumScale : usableHeight / spanY;
  return createViewport(
    centerX,
    centerY,
    clampViewportScale(Math.min(horizontalScale, verticalScale), MIN_VIEWPORT_SCALE, maximumScale),
  );
}

function niceCeil(value: number): number {
  if (!Number.isFinite(value) || value <= 0) {
    return 1;
  }
  const exponent = Math.floor(Math.log10(value));
  const magnitude = 10 ** exponent;
  const normalized = value / magnitude;
  if (normalized <= 1) {
    return magnitude;
  }
  if (normalized <= 2) {
    return 2 * magnitude;
  }
  if (normalized <= 5) {
    return 5 * magnitude;
  }
  return 10 * magnitude;
}

function niceFloor(value: number): number {
  if (!Number.isFinite(value) || value <= 0) {
    return 1;
  }
  const exponent = Math.floor(Math.log10(value));
  const magnitude = 10 ** exponent;
  const normalized = value / magnitude;
  if (normalized >= 5) {
    return 5 * magnitude;
  }
  if (normalized >= 2) {
    return 2 * magnitude;
  }
  return magnitude;
}

export function gridStepForScale(scale: number, targetPixels = 80): number {
  return niceCeil(targetPixels / scale);
}

export function scaleBarForViewport(
  viewport: Viewport,
  targetPixels = 100,
): { distanceMeters: number; pixels: number } {
  const distanceMeters = niceFloor(targetPixels / viewport.scale);
  return {
    distanceMeters,
    pixels: distanceMeters * viewport.scale,
  };
}

export function computeVisibleGrid(
  viewport: Viewport,
  width: number,
  height: number,
  targetPixels = 80,
): { step: number; verticalX: number[]; horizontalY: number[] } {
  const step = gridStepForScale(viewport.scale, targetPixels);
  const topLeft = screenToWorld({ u: 0, v: 0 }, viewport, width, height);
  const bottomRight = screenToWorld({ u: width, v: height }, viewport, width, height);
  const minX = Math.min(topLeft.x, bottomRight.x);
  const maxX = Math.max(topLeft.x, bottomRight.x);
  const minY = Math.min(topLeft.y, bottomRight.y);
  const maxY = Math.max(topLeft.y, bottomRight.y);

  const verticalX: number[] = [];
  const startX = Math.ceil(minX / step) * step;
  for (let x = startX; x <= maxX && verticalX.length < 200; x += step) {
    verticalX.push(Object.is(x, -0) ? 0 : x);
  }
  const horizontalY: number[] = [];
  const startY = Math.ceil(minY / step) * step;
  for (let y = startY; y <= maxY && horizontalY.length < 200; y += step) {
    horizontalY.push(Object.is(y, -0) ? 0 : y);
  }
  return { step, verticalX, horizontalY };
}
