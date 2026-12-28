import { Layer, Stage, Text } from 'react-konva';
import { useEffect, useRef, useState } from 'react';

import type { ConnectionStatus } from '../api/socket';

export interface CanvasShellProps {
  frame: string;
  connectionStatus: ConnectionStatus;
  framesError: boolean;
}

interface CanvasSize {
  width: number;
  height: number;
}

const FALLBACK_SIZE: CanvasSize = { width: 960, height: 540 };

export function CanvasShell({ frame, connectionStatus, framesError }: CanvasShellProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState<CanvasSize>(FALLBACK_SIZE);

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
      const width = Math.max(1, Math.round(entry.contentRect.width));
      const height = Math.max(1, Math.round(entry.contentRect.height));
      setSize({ width, height });
    });
    observer.observe(container);
    return () => observer.disconnect();
  }, []);

  const statusText = framesError
    ? 'Frame 配置不可用'
    : connectionStatus === 'unsynced'
      ? '连接未同步，空间操作暂停'
      : '空间画布容器';

  return (
    <section className="canvas-shell" aria-label="二维空间画布">
      <div className="canvas-surface" ref={containerRef}>
        <Stage width={size.width} height={size.height}>
          <Layer>
            <Text
              x={32}
              y={32}
              text={`当前视图：${frame}`}
              fill="#dbeafe"
              fontSize={18}
              fontStyle="bold"
            />
            <Text x={32} y={72} text={statusText} fill="#93c5fd" fontSize={14} />
            <Text
              x={32}
              y={104}
              text="空间坐标变换、视口与选点将在 P6-06 接入"
              fill="#94a3b8"
              fontSize={14}
            />
          </Layer>
        </Stage>
      </div>
    </section>
  );
}
