# 站点操作说明

本说明适用于已通过 [安装前检查](../README.md) 的单容器 Mock 站点。首次准备凭据见 [身份材料说明](site-secrets.md)，异常处理见 [诊断说明](diagnostics.md)。

当前阶段只要求本机部署、本机浏览器访问和三台 Mock 设备；下文的可信局域网异机访问属于扩展配置。

## 启动与只读确认

```bash
docker compose --env-file .env -f compose.yaml up -d --no-build --pull never
docker compose --env-file .env -f compose.yaml ps
docker compose --env-file .env -f compose.yaml exec -T command-platform \
  /usr/bin/supervisorctl -c /etc/command-platform/supervisord.conf status </dev/null
bash bin/status --wait 60
```

`bin/status` 最多等待指定秒数（默认 30 秒，最大 3600 秒）。退出 0 只表示 `READY`：

| 输出前缀 | 含义 |
|---|---|
| `READY` | 五进程运行，只读接口和可接纳条件已通过 |
| `STARTING` | 进程仍在启动，检查尚未完成 |
| `UNREADY` | 检查失败，需查看具体错误或容器日志 |
| `DRAINING` | 正在正常停站，新任务不会重新放行 |
| `FAULT` | 本轮已固化异常，健康检查不会恢复接纳 |
| `STOPPED` / `NOT_STARTED` | 容器已停止或尚未创建 |

## 默认本机与可信局域网访问

默认 `.env.example` 使用 `127.0.0.1:8080`。该模式只允许部署主机本机访问，另一台主机不应能通过站点局域网地址进入。

需要异机演示时：

1. 先正常停站并执行 `docker compose --env-file .env -f compose.yaml down --remove-orphans`。
2. 将 `.env` 的 `WEB_BIND_IP` 改为本机在可信局域网中的明确 IP，保持 `WEB_PORT` 为唯一发布端口。
3. 在主机防火墙限制可访问来源为获准测试主机。
4. 重新执行 `bash bin/preflight`、`docker compose ... up -d --no-build --pull never` 和 `bash bin/status --wait 60`。

预检拒绝 `0.0.0.0` 和 `::`。只发布 Gateway 的 Web 端口；Router 7447、内部指标 9102–9105 和管理 socket 均不得作为宿主端口开放。当前无登录认证，任何可访问工作台的浏览器共享同一单用户操作能力。

## 最短演示

1. 打开工作台，切换 map1、map2、map3，确认可见设备数分别为 2、2、1。UAV-001 在 map1 显示为 `(95, 30, 5)`，其原始坐标位于 map2 的 `(10, 5, 0)`；DOG-001 没有导航入口。
2. 对 UAV-001 发起导航，目标位于 map2。观察任务登记、反馈、设备移动、资源占用、成功结果和资源恢复 `FREE`。
3. 发起较远任务 A，确认设备已占用后，以新请求对同一设备提交任务 B。B 应失败为 `DEVICE_BUSY` 且不产生设备入队，A 继续执行。
4. 在 A 仍活动时请求取消，等待实际停止确认、`CANCELED` 和资源释放；若自然成功先完成，记录真实结果并另选更远目标重做取消验证。
5. 在任务 C 执行期间刷新页面或断开重连，页面应按原 `task_id` 读回状态，不重复提交。
6. 使用任务 ID 关联 Container 日志和内部指标，核对一次登记到设备入队、停止与释放的过程。

## 正常停站

1. 在仍有活动任务时运行 `bash bin/stop-site`，预期退出非零并列出任务、设备或资源阻塞项，其他进程保持运行。
2. 等待任务结束，或通过工作台显式取消并等待真实停止；不要直接强制移除容器。
3. 再次运行 `bash bin/stop-site`。脚本先确认 Task Control 停止接纳，再按 Gateway → Task Control → Device Manager → Resource Manager → Router 顺序收尾，最后停止 Supervisor 和容器。
4. 命令退出 0 后执行：

```bash
docker compose --env-file .env -f compose.yaml down --remove-orphans
```

`bin/stop-site` 失败时不得继续执行 `compose down`；先按 [诊断说明](diagnostics.md) 核实阻塞项。

## 重装与版本更换

1. 保存脱敏的 `.env`、配置差异、镜像 ID、日志和当前状态。
2. 使用 `bash bin/stop-site` 正常停站，再执行 `docker compose ... down --remove-orphans`。
3. 校验新包 `SHA256SUMS`，导入新 `command-platform.tar`，核对 manifest 中的镜像 ID、版本和架构。
4. 更新 `.env` 的 `PLATFORM_IMAGE` 为新 manifest 引用；按新说明同步配置差异，保持站点凭据在包外。
5. 对新包重新运行 `bash bin/preflight`、启动和 `bash bin/status --wait 60`。

Task、Goal、Claim 和请求判重记录仅存在于内存。新容器总是新的运行，不恢复旧站点状态，也不得向新站点补发旧请求。
