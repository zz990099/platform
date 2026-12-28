import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { useRafBatchedValue } from './useRafBatchedValue';

afterEach(() => {
  vi.useRealTimers();
});

describe('useRafBatchedValue', () => {
  it('applies only the latest value once per animation frame', () => {
    vi.useFakeTimers();
    const { result, rerender, unmount } = renderHook(({ value }) => useRafBatchedValue(value), {
      initialProps: { value: 1 },
    });
    expect(result.current).toBe(1);

    rerender({ value: 2 });
    rerender({ value: 3 });
    expect(result.current).toBe(1);
    act(() => {
      vi.advanceTimersByTime(16);
    });
    expect(result.current).toBe(3);
    unmount();
  });

  it('cancels a pending frame on unmount', () => {
    vi.useFakeTimers();
    const cancelAnimationFrame = vi.fn();
    const requestAnimationFrame = vi.fn(() => 7);
    Object.defineProperty(window, 'requestAnimationFrame', {
      configurable: true,
      value: requestAnimationFrame,
    });
    Object.defineProperty(window, 'cancelAnimationFrame', {
      configurable: true,
      value: cancelAnimationFrame,
    });

    const { rerender, unmount } = renderHook(({ value }) => useRafBatchedValue(value), {
      initialProps: { value: 1 },
    });
    rerender({ value: 2 });
    expect(requestAnimationFrame).toHaveBeenCalledTimes(1);
    unmount();
    expect(cancelAnimationFrame).toHaveBeenCalledWith(7);
    Object.defineProperty(window, 'requestAnimationFrame', {
      configurable: true,
      value: undefined,
    });
    Object.defineProperty(window, 'cancelAnimationFrame', { configurable: true, value: undefined });
  });
});
