import { act, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it } from 'vitest';

import { App } from './App';
import { useWorkbenchStore } from './state/store';
import { FakeGatewayApi, FakeSocketFactory } from './test/fakes';

beforeEach(() => {
  useWorkbenchStore.getState().resetInteraction();
});

describe('App', () => {
  it('assembles the dark workbench shell and owns a single socket lifecycle', async () => {
    const api = new FakeGatewayApi();
    const sockets = new FakeSocketFactory();
    const rendered = render(
      <App
        api={api}
        webSocketFactory={sockets.create}
        eventUrl="ws://gateway.test/api/v1/events"
      />,
    );
    expect(screen.getByText('指令调度平台')).toBeInTheDocument();
    expect(sockets.sockets).toHaveLength(1);

    const socket = sockets.sockets[0];
    if (socket === undefined) {
      throw new Error('socket missing');
    }
    await act(async () => {
      socket.emitReady();
      await Promise.resolve();
    });
    expect(await screen.findByText('模拟无人机')).toBeInTheDocument();

    rendered.unmount();
    expect(sockets.activeSockets()).toHaveLength(0);
  });
});
