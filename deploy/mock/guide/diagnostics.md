# 异常诊断与状态核实

站点检查、任务状态和进程状态是不同事实。不要仅凭容器仍在运行、任务列表为空或页面可打开就判断可以停站。

## 常用只读检查

```bash
docker compose --env-file .env -f compose.yaml ps
docker compose --env-file .env -f compose.yaml exec -T command-platform \
  /usr/bin/supervisorctl -c /etc/command-platform/supervisord.conf status </dev/null
docker compose --env-file .env -f compose.yaml exec -T command-platform /opt/platform/bin/check-site </dev/null
bash bin/status --wait 0
docker compose --env-file .env -f compose.yaml logs --no-color command-platform
```

Supervisor 配置固定在 `/etc/command-platform/supervisord.conf`，手工调用 `supervisorctl` 必须显式传 `-c`；省略该参数会访问默认 `/var/run/supervisor.sock` 并报错。

镜像内部 `check-site` 返回非零时，`stderr` 给出具体配置、权限、进程、就绪记录或只读接口失败原因。`bin/status` 将常见结果归类为 `STARTING`、`UNREADY`、`DRAINING`、`FAULT` 或 `ERROR`。

## 接纳标记

`/run/command-platform/site` 只存在于当前容器本次运行：

- `ready.json` 由健康检查在五进程和只读链路通过后刷新，带单调时钟有效期。
- `draining.json` 由正常停站首次写入，之后健康检查不能重新放行新任务。
- `fault.json` 保存首个受管进程异常，优先级高于 draining 和 ready；本轮不会自动清除。

`check-site` 与 `bin/status` 均不会在故障或停站后重新开启接纳。容器 unhealthy 不是业务拒绝的全部证据，Task Control 的本地接纳门才是新任务拒绝点。

## 异常退出

任一 Router、Resource Manager、Device Manager、Task Control 或 Gateway 异常退出时：

- Supervisor 不自动重启，Compose 不自动重启容器。
- 后续检查固化首个 `PROCESS_NOT_RUNNING` 故障，Task Control 停止接纳新意图。
- 保留剩余可用进程用于只读诊断和已有操作的收尾。
- 不重建设备进程后沿用旧状态，不由其他服务强行释放未核实引用。

若 Resource Manager 已退出，不能推断资源为 `FREE`。若设备停止未确认或 Claim 清理未确认，保持现场并记录关联 ID。需要恢复服务时，先保存诊断，再停止容器并以全新运行重新部署。

## 停站阻塞

`stop-site` 返回非零时，错误文本会列出具体阻塞项。常见处理：

| 阻塞项 | 处理 |
|---|---|
| `PENDING` / `RUNNING` / `CANCELING` 任务 | 等待自然结束，或通过工作台取消并等待真实停止 |
| 设备资源 `OCCUPIED` | 核实对应任务和取消结果，不直接释放 |
| 资源/状态 `UNKNOWN` 或读取错误 | 保留现场，依据链路可用性核实；无法核实时停止正常停站流程 |
| Task Control 活动任务非零 | 用工作台查询、取消或显式恢复结果 |
| Device Manager 活动 Goal 或待核实 Claim 非零 | 等待操作或清理确认；不得强制丢弃引用 |
| 控制或状态记录过期 | 检查对应进程是否仍在运行、事件循环是否卡住和日志错误 |

`stop-site` 不主动取消任务，也不通过 Supervisor 超时强杀冒充有序退出。阻塞消除前，容器和下游服务应保持运行。

## 内部指标与日志

四个业务进程的 Prometheus 指标只监听容器回环地址 9102–9105，不发布到宿主机。例如读取 Task Control 和 Device Manager 指标：

```bash
docker compose --env-file .env -f compose.yaml exec -T command-platform \
  /opt/platform/venv/bin/python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9104/metrics').read().decode())" </dev/null
docker compose --env-file .env -f compose.yaml exec -T command-platform \
  /opt/platform/venv/bin/python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9103/metrics').read().decode())" </dev/null
```

JSON 日志使用固定关联字段 `request_id`、`task_id`、`goal_id`、`claim_id`、`device_id`，并限制任意日志附加字段。日志与报告不得包含私钥、凭据、认证头或原始证书材料。

## 上报材料

保存异常时应包含：候选版本、manifest 镜像 ID、脱敏配置差异、发生时间和对应 PID、`fault.json` 或 `draining.json`、五个进程状态、关联任务/资源记录、检查与停站退出码。不要修改原包后继续引用旧 `SHA256SUMS`。
