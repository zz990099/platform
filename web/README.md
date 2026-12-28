# command_platform Web 工作台

`web/` 是 Phase 6B 的 React 单页工作台，使用 React 18.3.1、TypeScript 5.9.3 strict、Vite 6.4.6、pnpm 12.26.0、Ant Design、TanStack Query、Zustand、Konva 与 react-konva。工具链固定在 Node 18.20.8，避免引入要求 Node 20+ 的 Vite/Vitest/ESLint 主版本。

## 本地命令

```bash
cd web
pnpm install --frozen-lockfile
pnpm run format:check
pnpm run lint
pnpm run typecheck
pnpm run test:coverage
pnpm run build
```

开发代理默认把 `/api/v1` 的 HTTP 与 WebSocket 请求转发到 `http://127.0.0.1:8080`，可用环境变量覆盖：

```bash
GATEWAY_ORIGIN=http://127.0.0.1:8080 pnpm run dev
```

生产构建输出到 `web/dist/`，运行时从同源 `/api/v1` 读取 HTTP 与 WebSocket 数据。页面不直接连接 Zenoh，也不创建 ActionClient。

## 数据归属

- `src/api/` 负责 HTTP/WS 传输、严格运行时校验与 `GatewayEventConnection` 代次管理。
- `src/state/taskMerge.ts` 以 `task_id` 和 BigInt revision 合并任务摘要/详情，防止迟到列表覆盖实时事件。
- `src/state/deviceMerge.ts` 独立合并设备连接与位姿，并标记过期、定位冲突与单设备补查需求。
- `src/state/trajectory.ts` 按设备保留最近 100 个有效原始 XYZ 观测，断线、离线、失去定位或切系时开启新段。
- TanStack Query 持有服务和事件合并后的业务缓存；Zustand 只保存连接状态、选择、不可用提示和轨迹。

当前片只交付工程、数据层、页面骨架与 P6-05 视图状态；完整空间变换、画布交互与任务提交表单按 P6-06、P6-07 推进。
