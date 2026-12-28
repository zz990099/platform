import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ConfigProvider, theme } from 'antd';
import { useState } from 'react';

import type { GatewayApi } from './api/client';
import type { GatewayWebSocketFactory } from './api/socket';
import { Workbench } from './workbench/Workbench';

export interface AppProps {
  api?: GatewayApi;
  webSocketFactory?: GatewayWebSocketFactory;
  eventUrl?: string;
}

export function App({ api, webSocketFactory, eventUrl }: AppProps = {}) {
  const [queryClient] = useState(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: {
            retry: false,
            refetchOnWindowFocus: false,
          },
        },
      }),
  );

  return (
    <QueryClientProvider client={queryClient}>
      <ConfigProvider
        theme={{
          algorithm: theme.darkAlgorithm,
          token: {
            colorBgBase: '#0b1220',
            colorBgContainer: '#111b2e',
            colorBorder: '#2a3a55',
            borderRadius: 8,
          },
        }}
      >
        <Workbench api={api} webSocketFactory={webSocketFactory} eventUrl={eventUrl} />
      </ConfigProvider>
    </QueryClientProvider>
  );
}
