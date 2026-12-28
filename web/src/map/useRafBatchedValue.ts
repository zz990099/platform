import { useEffect, useRef, useState } from 'react';

type FrameHandle =
  { kind: 'raf'; id: number } | { kind: 'timeout'; id: ReturnType<typeof setTimeout> };

function scheduleFrame(callback: FrameRequestCallback): FrameHandle {
  if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
    return { kind: 'raf', id: window.requestAnimationFrame(callback) };
  }
  return {
    kind: 'timeout',
    id: setTimeout(() => callback(performance.now()), 16),
  };
}

function cancelScheduledFrame(handle: FrameHandle): void {
  if (handle.kind === 'raf') {
    window.cancelAnimationFrame(handle.id);
    return;
  }
  clearTimeout(handle.id);
}

export function useRafBatchedValue<T>(value: T): T {
  const [displayed, setDisplayed] = useState(value);
  const latestRef = useRef(value);
  const frameRef = useRef<FrameHandle | null>(null);

  useEffect(() => {
    latestRef.current = value;
    if (frameRef.current !== null) {
      return;
    }
    frameRef.current = scheduleFrame(() => {
      frameRef.current = null;
      setDisplayed(latestRef.current);
    });
  }, [value]);

  useEffect(
    () => () => {
      if (frameRef.current !== null) {
        cancelScheduledFrame(frameRef.current);
        frameRef.current = null;
      }
    },
    [],
  );

  return displayed;
}
