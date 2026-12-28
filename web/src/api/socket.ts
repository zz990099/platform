import type { DeviceStateEvent, GatewayEvent, TaskStateEvent } from './types';
import { PayloadValidationError, parseGatewayEvent } from './validation';

export type ConnectionStatus = 'connecting' | 'synced' | 'unsynced';
export interface GatewayWebSocket {
  onopen: ((event: Event) => void) | null;
  onmessage: ((event: MessageEvent<unknown>) => void) | null;
  onerror: ((event: Event) => void) | null;
  onclose: ((event: CloseEvent) => void) | null;
  close(code?: number, reason?: string): void;
}
export type GatewayWebSocketFactory = (url: string) => GatewayWebSocket;
type LiveEvent = DeviceStateEvent | TaskStateEvent;

interface GatewayEventConnectionHandlers {
  onStatus(status: ConnectionStatus): void;
  onAttempt(generation: number): void;
  onReady(generation: number): void;
  onEvent(generation: number, event: LiveEvent): void;
  onProtocolError(generation: number, error: unknown): void;
}

interface GatewayEventConnectionOptions {
  url: string;
  factory: GatewayWebSocketFactory;
  handlers: GatewayEventConnectionHandlers;
  reconnectBaseMs?: number;
  reconnectMaxMs?: number;
}

export function resolveGatewayEventsUrl(
  explicitUrl?: string,
  locationLike: Pick<Location, 'href' | 'protocol'> = window.location,
): string {
  if (explicitUrl !== undefined && explicitUrl.length > 0) {
    return explicitUrl;
  }
  const url = new URL('/api/v1/events', locationLike.href);
  url.protocol = locationLike.protocol === 'https:' ? 'wss:' : 'ws:';
  return url.toString();
}

export function createBrowserWebSocket(url: string): GatewayWebSocket {
  const socket = new WebSocket(url);
  const adapter: GatewayWebSocket = {
    onopen: null,
    onmessage: null,
    onerror: null,
    onclose: null,
    close(code, reason) {
      socket.close(code, reason);
    },
  };
  socket.onopen = (event) => adapter.onopen?.(event);
  socket.onmessage = (event) => adapter.onmessage?.(event);
  socket.onerror = (event) => adapter.onerror?.(event);
  socket.onclose = (event) => adapter.onclose?.(event);
  return adapter;
}

export class GatewayEventConnection {
  private readonly url: string;
  private readonly factory: GatewayWebSocketFactory;
  private readonly handlers: GatewayEventConnectionHandlers;
  private readonly reconnectBaseMs: number;
  private readonly reconnectMaxMs: number;
  private socket: GatewayWebSocket | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private generation = 0;
  private attempts = 0;
  private stopped = false;

  public constructor(options: GatewayEventConnectionOptions) {
    this.url = options.url;
    this.factory = options.factory;
    this.handlers = options.handlers;
    this.reconnectBaseMs = options.reconnectBaseMs ?? 1_000;
    this.reconnectMaxMs = options.reconnectMaxMs ?? 10_000;
  }

  public get currentGeneration(): number {
    return this.generation;
  }

  public start(): void {
    if (this.stopped) {
      return;
    }
    this.handlers.onStatus('connecting');
    this.open();
  }

  public stop(): void {
    this.stopped = true;
    this.clearReconnectTimer();
    this.disposeSocket();
  }

  private open(): void {
    if (this.stopped) {
      return;
    }
    this.generation += 1;
    const generation = this.generation;
    this.handlers.onAttempt(generation);

    let socket: GatewayWebSocket;
    try {
      socket = this.factory(this.url);
    } catch {
      this.handlers.onStatus('unsynced');
      this.scheduleReconnect();
      return;
    }
    this.socket = socket;

    socket.onmessage = (event) => {
      if (this.stopped || generation !== this.generation) {
        return;
      }
      this.handleMessage(generation, event.data);
    };
    socket.onerror = () => {
      this.handleDisconnect(generation);
    };
    socket.onclose = () => {
      this.handleDisconnect(generation);
    };
  }

  private handleMessage(generation: number, data: unknown) {
    if (typeof data !== 'string') {
      this.handlers.onProtocolError(
        generation,
        new PayloadValidationError('$', 'WebSocket frame must be text JSON'),
      );
      return;
    }

    let event: GatewayEvent;
    try {
      event = parseGatewayEvent(JSON.parse(data) as unknown);
    } catch (error) {
      this.handlers.onProtocolError(generation, error);
      return;
    }

    if (event.type === 'ready') {
      this.attempts = 0;
      this.handlers.onStatus('synced');
      this.handlers.onReady(generation);
      return;
    }
    this.handlers.onEvent(generation, event);
  }

  private handleDisconnect(generation: number): void {
    if (this.stopped || generation !== this.generation) {
      return;
    }
    this.disposeSocket();
    this.handlers.onStatus('unsynced');
    this.scheduleReconnect();
  }

  private disposeSocket(): void {
    const socket = this.socket;
    this.socket = null;
    if (socket === null) {
      return;
    }
    socket.onopen = null;
    socket.onmessage = null;
    socket.onerror = null;
    socket.onclose = null;
    try {
      socket.close();
    } catch {
      // Closing an already-closed test or browser socket is harmless.
    }
  }

  private scheduleReconnect(): void {
    if (this.stopped || this.reconnectTimer !== null) {
      return;
    }
    this.attempts += 1;
    const delay = Math.min(
      this.reconnectMaxMs,
      this.reconnectBaseMs * 2 ** Math.max(0, this.attempts - 1),
    );
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.open();
    }, delay);
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }
}
