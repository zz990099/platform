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
pnpm run e2e
```

开发代理默认把 `/api/v1` 的 HTTP 与 WebSocket 请求转发到 `http://127.0.0.1:8080`，可用环境变量覆盖：

```bash
GATEWAY_ORIGIN=http://127.0.0.1:8080 pnpm run dev
```

生产构建输出到 `web/dist/`，运行时从同源 `/api/v1` 读取 HTTP 与 WebSocket 数据。`vite preview` 使用相同的 `GATEWAY_ORIGIN` 代理 HTTP 与 WebSocket，供真实站点联调托管构建产物。页面不直接连接 Zenoh，也不创建 ActionClient。

`pnpm run e2e` 默认启动 Vite 开发服务并使用系统 Chrome（可通过 `PLAYWRIGHT_CHANNEL` 覆盖）；如已提供 `GATEWAY_URL`，则直接访问该站点。P6-06/P6-07 用例只在浏览器的网络层拦截 `/api/v1` HTTP/WS 并捕获实际请求载荷，不改生产代码。P6-08 的真实进程与真实浏览器用例由仓库根目录的 `uv run --locked pytest -q tests/integration/phase6` 启动，使用独立的 `playwright.real.config.ts`、真实 Gateway 与同源 `vite preview` 站点。

## 数据归属

- `src/api/` 负责 HTTP/WS 传输、严格运行时校验与 `GatewayEventConnection` 代次管理。
- `src/state/taskMerge.ts` 以 `task_id` 和 BigInt revision 合并任务摘要/详情，防止迟到列表覆盖实时事件。
- `src/state/deviceMerge.ts` 独立合并设备连接与位姿，并标记过期、定位冲突与单设备补查需求。
- `src/state/trajectory.ts` 按设备保留最近 100 个有效原始 XYZ 观测，断线、离线、失去定位或切系时开启新段。
- `src/geometry/` 是纯数学与场景投影层：消费 Gateway 规范化的 xyzw 变换、处理 Frame 图、视口正反映射、设备/任务目标/轨迹投影与选点绑定校验。
- `src/map/` 使用 Konva 分层绘制网格、轨迹、设备/目标/预览与比例尺，按动画帧合并场景更新；`src/state/store.ts` 保存各 Frame 独立视口和原始 Frame 选点草稿。
- `src/tasks/` 是静态 TaskUIRegistry、契约/设备能力交集、Move-To 表单与任务详情组件；提交只发一次 UUID 请求，未知回执保留原请求，人工按原 request_id 只读核实，未命中仍保持未知，不重发，取消与恢复结果使用独立在途状态。
- TanStack Query 持有服务和事件合并后的业务缓存；Zustand 保存连接状态、选择和详情模式、视口、轨迹、表单与提交交互。

P6-05–P6-07 已交付；P6-08 已接入三设备真实进程联调与真实浏览器验证，P6-09 补齐精确故障注入与全量回归报告。
