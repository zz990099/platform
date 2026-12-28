import { afterEach, describe, expect, it, vi } from 'vitest';

import { deviceStateEventFixture, taskRunningEventFixture } from '../test/fixtures';
import {
  GatewayEventConnection,
  resolveGatewayEventsUrl,
  type ConnectionStatus,
  type GatewayWebSocket,
} from './socket';

class FakeSocket implements GatewayWebSocket {
  public readonly url: string;
  public onopen: ((event: Event) => void) | null = null;
  public onmessage: ((event: MessageEvent<unknown>) => void) | null = null;
  public onerror: ((event: Event) => void) | null = null;
  public onclose: ((event: CloseEvent) => void) | null = null;
  public closeCalls = 0;
  public throwOnClose = false;

  public constructor(url: string) {
    this.url = url;
  }

  public close(): void {
    this.closeCalls += 1;
    if (this.throwOnClose) {
      throw new Error('already closed');
    }
  }

  public emitMessage(data: unknown): void {
    this.onmessage?.(new MessageEvent('message', { data }));
  }

  public emitError(): void {
    this.onerror?.(new Event('error'));
  }

  public emitClose(): void {
    this.onclose?.(new Event('close') as CloseEvent);
  }
}

function createHarness() {
  const sockets: FakeSocket[] = [];
  const statuses: ConnectionStatus[] = [];
  const attempts: number[] = [];
  const ready: number[] = [];
  const events: unknown[] = [];
  const protocolErrors: unknown[] = [];
  let failNextFactory = false;

  const factory = vi.fn((url: string) => {
    if (failNextFactory) {
      failNextFactory = false;
      throw new Error('factory failed');
    }
    const socket = new FakeSocket(url);
    sockets.push(socket);
    return socket;
  });
  const connection = new GatewayEventConnection({
    url: 'ws://gateway.test/api/v1/events',
    factory,
    reconnectBaseMs: 100,
    reconnectMaxMs: 150,
    handlers: {
      onStatus(status) {
        statuses.push(status);
      },
      onAttempt(generation) {
        attempts.push(generation);
      },
      onReady(generation) {
        ready.push(generation);
      },
      onEvent(generation, event) {
        events.push({ generation, event });
      },
      onProtocolError(generation, error) {
        protocolErrors.push({ generation, error });
      },
    },
  });

  return {
    connection,
    factory,
    sockets,
    statuses,
    attempts,
    ready,
    events,
    protocolErrors,
    failFactoryOnce() {
      failNextFactory = true;
    },
  };
}

afterEach(() => {
  vi.useRealTimers();
});

describe('Gateway WebSocket URL', () => {
  it('resolves same-origin ws/wss URLs and preserves explicit URLs', () => {
    expect(
      resolveGatewayEventsUrl(undefined, {
        href: 'http://localhost:5173/workbench',
        protocol: 'http:',
      }),
    ).toBe('ws://localhost:5173/api/v1/events');
    expect(
      resolveGatewayEventsUrl(undefined, {
        href: 'https://platform.example/workbench',
        protocol: 'https:',
      }),
    ).toBe('wss://platform.example/api/v1/events');
    expect(resolveGatewayEventsUrl('ws://gateway.test/custom')).toBe('ws://gateway.test/custom');
  });
});

describe('GatewayEventConnection', () => {
  it('receives ready and live events with a stable generation', () => {
    const harness = createHarness();
    harness.connection.start();

    expect(harness.statuses).toEqual(['connecting']);
    expect(harness.attempts).toEqual([1]);
    expect(harness.sockets[0]?.url).toBe('ws://gateway.test/api/v1/events');

    const socket = harness.sockets[0];
    if (socket === undefined) {
      throw new Error('socket was not created');
    }
    socket.emitMessage(JSON.stringify({ type: 'ready', data: {} }));
    expect(harness.statuses).toEqual(['connecting', 'synced']);
    expect(harness.ready).toEqual([1]);

    socket.emitMessage(JSON.stringify(deviceStateEventFixture));
    socket.emitMessage(JSON.stringify(taskRunningEventFixture));
    expect(harness.events).toHaveLength(2);
    expect(harness.events[0]).toMatchObject({ generation: 1 });
  });

  it('ignores malformed frames without disconnecting', () => {
    const harness = createHarness();
    harness.connection.start();
    const socket = harness.sockets[0];
    if (socket === undefined) {
      throw new Error('socket was not created');
    }

    socket.emitMessage('{bad json');
    socket.emitMessage(42);
    socket.emitMessage(JSON.stringify({ type: 'future.event', data: {} }));
    expect(harness.protocolErrors).toHaveLength(3);
    expect(harness.statuses).toEqual(['connecting']);
    expect(harness.events).toEqual([]);
  });

  it('reconnects with bounded exponential backoff and drops old callbacks', () => {
    vi.useFakeTimers();
    const harness = createHarness();
    harness.connection.start();
    const first = harness.sockets[0];
    if (first === undefined) {
      throw new Error('socket was not created');
    }
    const staleMessageHandler = first.onmessage;

    first.emitError();
    first.emitClose();
    expect(harness.statuses).toEqual(['connecting', 'unsynced']);
    expect(first.closeCalls).toBe(1);

    vi.advanceTimersByTime(99);
    expect(harness.sockets).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(harness.sockets).toHaveLength(2);
    expect(harness.attempts).toEqual([1, 2]);
    expect(harness.connection.currentGeneration).toBe(2);

    staleMessageHandler?.(
      new MessageEvent('message', { data: JSON.stringify(taskRunningEventFixture) }),
    );
    expect(harness.events).toEqual([]);

    const second = harness.sockets[1];
    if (second === undefined) {
      throw new Error('reconnect socket was not created');
    }
    second.emitClose();
    vi.advanceTimersByTime(149);
    expect(harness.sockets).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(harness.sockets).toHaveLength(3);
    expect(harness.attempts).toEqual([1, 2, 3]);
  });

  it('survives factory errors, ignores close errors, and stops all reconnect work', () => {
    vi.useFakeTimers();
    const harness = createHarness();
    harness.failFactoryOnce();
    harness.connection.start();
    expect(harness.sockets).toHaveLength(0);
    vi.advanceTimersByTime(100);
    expect(harness.sockets).toHaveLength(1);
    expect(harness.attempts).toEqual([1, 2]);

    const socket = harness.sockets[0];
    if (socket === undefined) {
      throw new Error('socket was not created');
    }
    socket.throwOnClose = true;
    socket.emitClose();
    expect(socket.closeCalls).toBe(1);
    harness.connection.stop();
    vi.advanceTimersByTime(10_000);
    expect(harness.sockets).toHaveLength(1);
  });
});
