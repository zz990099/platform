# Phase 6 三设备真实进程联调与演示

Phase 6C 使用独立的隔离 Router、临时站点、临时端口和临时配置，把真实 Resource Manager、Device Manager、Task Control、Web Gateway、构建后的 Web 工作台和系统 Chrome 串成一条可复现链路。它不依赖外部真实设备、固定站点地址、持久化数据库或多用户身份。

## 复现环境

- Python 3.12 与仓库锁定的 `uv`
- Node 18.20.8、pnpm 12.26.0 与已安装的 Web 依赖
- 系统 Chrome（Playwright `channel` 缺省为 `chrome`）
- 隔离 Router：优先使用 `.artifacts/toolchain/zenohd/bin/zenohd`；没有本地二进制时由 `tests/support/router.py` 启动独立 Compose 项目

在仓库根目录执行：

```bash
uv sync --all-packages --locked
(cd web && pnpm install --frozen-lockfile)
uv run --locked pytest -q tests/integration/phase6
```

运行 P6-09 精确故障与双页面指标：

```bash
uv run --locked pytest -q tests/fault/phase6 tests/integration/phase6/test_two_page_metrics.py
```

`tests/integration/phase6` 的三设备夹具使用 `tests/fixtures/web/site/`：

- `ROBOT-001`：`map1 (10,10,0)`，0°
- `UAV-001`：`map2 (10,5,0)`，0°，支持 `navigation/navigate`
- `DOG-001`：`map3 (20,30,0)`，45°，不支持导航

## 启动与退出

夹具按以下顺序启动，并用就绪文件、HTTP 200 或 SDK 服务匹配确认，不依赖固定 sleep：

1. 隔离 Router。
2. Resource Manager 进程。
3. Device Manager 进程（加载站点 MockAdapter 与三台设备）。
4. Task Control 进程（P6-09 故障用例使用测试专用 worker）。
5. Uvicorn Web Gateway。
6. 对 `web/dist` 启动 `vite preview`，通过 `GATEWAY_ORIGIN` 同源代理 `/api/v1` HTTP/WS。
7. 启动系统 Chrome 运行 `web/e2e-real/` 场景。

正常退出顺序固定为：关闭浏览器页面 → 停止 Vite preview → 停止 Gateway → 停止 Task Control（等待活动任务结束）→ 停止 Device Manager（存在未终态 Goal 时拒绝关闭）→ 停止 Resource Manager → 关闭 Router。若存在未确认停止的 Claim，测试先保留现场并用独立测试控制确认，不能通过清空内存伪造释放。

测试专用 worker 的虚拟时钟、文件屏障和会话失联注入只在 `tests/support/phase6_site_worker.py --faults` 中启用；处理器异常退出后按原 Claim 精确 Release，后继操作由设备适配器决定是否接纳；生产 Gateway、Task Control、Device Manager 与 Mock 配置不包含测试开关。双设备 Phase 4/5 回归继续使用 `UAV-001`、`UAV-002`，不得与三设备站点同时注册。

## 已知范围

- 仅单站、单用户、内存运行态与 Mock 设备；不包含真实设备接入、服务重启恢复、持久化、调度、多用户或前端插件。
- P6 的真实浏览器用例使用测试夹具编排服务；正式单容器静态托管、Supervisor、Compose 与离线交付由 Phase 8 完成。
- 主 JS chunk 约 927 kB 的体积提示保留，不改变功能正确性，也不阻塞 Phase 6 验收。
