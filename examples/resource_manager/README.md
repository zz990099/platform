# Resource Manager 示例

本目录提供独立的 Resource Manager 示例配置。服务只使用内存运行态，不依赖 Device Manager、Task Control、数据库或真实设备。

先启动仓库的隔离 Router，再启动 Resource Manager：

```bash
docker compose -f infra/router/compose.yaml up --detach
uv run --locked python -m resource_manager \
  --config examples/resource_manager/mock.yaml
```

`mock.yaml` 配置：

- `site_id`：本站点标识，处理器拒绝其他站点的请求。
- `retention_s`：近期 BUSY、RELEASED、WITHDRAWN 决定的保留时长，必须为正有限数。
- `router.endpoint`：Resource Manager 连接的 Zenoh Router 端点；与仓库 Compose 默认主机端口 `17447` 对应。

可选 `--ready-file <path>` 会在五个 Service 全部注册完成后原子写入就绪信息。发送 `SIGTERM` 或 `SIGINT` 会先停止服务、关闭 Node，再关闭共享 Session。

服务对外提供五个一元 Service：

- `resources/acquire`
- `resources/release`
- `resources/withdraw`
- `resources/get`
- `resources/get_claim`

首个正式写入角色为 Device Manager，Gateway 只允许读取 `resources/get` 摘要。角色边界由 Router 的 mTLS 与默认拒绝 ACL 约束；服务自身不开放修改内存的调试端点。
