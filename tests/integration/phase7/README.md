# Phase 7 运行期可靠性联调

Phase 7 复用 Phase 6 的真实三设备站点、隔离 Router、四个后端进程、Web Gateway 和系统 Chrome，不新增常驻服务或生产测试接口。测试控制、屏障、观察器和长测开关只位于 `tests/`。

## 环境与入口

在仓库根目录执行：

```bash
uv sync --all-packages --locked
(cd web && pnpm install --frozen-lockfile)
uv run --locked pytest --collect-only -q tests/integration/phase7
uv run --locked pytest -q tests/integration/phase7 \
  -m 'not phase7_soak'
```

P7-01 的定向入口为：

```bash
uv run --locked pytest -q \
  tests/integration/phase7/test_p701_baseline.py \
  tests/integration/phase7/test_p701_observations.py
```

P7-02 的提交未知、记录过期与结果等待入口为：

```bash
uv run --locked pytest -q \
  tests/integration/phase7/test_tracking.py -s
```

P7-03 的取消边界、同任务双 Claim 与精确释放入口为：

```bash
uv run --locked pytest -q \
  tests/integration/phase7/test_ownership.py -s
```

P7-04 的容量触顶、控制可用性与慢连接隔离入口为：

```bash
uv run --locked pytest -q \
  tests/integration/phase7/test_pressure.py -s
```

P7-05 的正常关闭与实际角色调用边界入口为：

```bash
uv run --locked pytest -q \
  tests/integration/phase7/test_boundaries.py -s
```

常规覆盖率脚本显式排除 `phase7_soak`。正式 A7-10 长测使用独立选择命令，不进入普通 PR 作业：

```bash
uv run --locked pytest -q tests/integration/phase7/test_mixed_run.py \
  -m phase7_soak
```

## 夹具与配置来源

- `tests/integration/phase7/conftest.py` 的 `phase7_site` 复用 `tests/support/phase6_site.py`，为每次运行分配独立临时目录、回环端口、Router 和三设备服务。
- 站点样本来自 `tests/fixtures/web/site/`；初始保留期为 60 秒，正常站点容量为 `max_tasks=64`。P7-01 不修改这些生产默认值。
- 每次启动在临时目录写入脱敏 `run.json`，记录候选提交、工作树状态、Python 实际版本、锁定工具链和测试参数，不保存本机路径、令牌或私钥。
- `observations.py` 只解析脱敏报告中的本轮入队、资源事件、活动引用、停止请求、待核实 Claim 和关闭状态，并转换为明确断言。
- P7-02 的测试专用能力包括 Task Control 手动时钟、ActionServer 虚拟结果时钟与 `TAG_CANCEL_REPLY_UNKNOWN=19`；这些开关只在测试 worker 中启用，生产服务不接受测试参数。
- `site_driver.py` 统一 P7 HTTP、控制文件和时钟助手；A7-05 复用 Phase 4 三进程夹具，新增 `a7_05_dual_claims` 客户端场景。
- P7-04 可通过 `phase7_site` 设置 `task_control_max_tasks`、`action_max_goals`、`gateway_metrics`、`gateway_faults` 与 `queue_capacity`；`phase6_site_worker.py --action-max-goals` 只降低测试进程 ActionServer 容量，`phase6_gateway_worker.py --faults` 只提供慢连接发送暂停、漏终态和单次资源查询失败，生产入口不增加调试接口。
- P7-05 复用 `phase7_site` 和 `Phase6Site` 的测试进程控制方法。`phase6_site_worker.py` 的 `attempt-close` 只在测试进程直接调用真实 `DeviceManagerRuntime.close()` 并记录拒绝或成功；A7-09 使用临时 mTLS CA、角色证书和默认拒绝 ACL，不提交凭据，不改变正式服务入口。

## P7-01 无故障对照

P7-01 复用既有真实浏览器脚本，先用无故障路径证明观察与清理可核对：

- `e2e-real/full-flow.spec.ts`：正常导航入队一次，接受与释放使用同一 `goal_id`/`claim_id`，错系任务零入队、零资源访问。
- `e2e-real/cancel-conflict.spec.ts`：执行中取消只入队一次并确认停止，异任务冲突零入队且 `Acquire=BUSY`、无释放，后继任务可成功。
- `test_p701_observations.py`：用合成报告确认观察器会拒绝重复入队、释放兄弟 Claim 和兄弟引用静默丢失，避免产生假通过。

## P7-02 提交未知、记录过期与结果等待

- A7-01：复用 `fault-normal.spec.ts` 覆盖 HTTP 回执截断，再以直接 HTTP 接纳丢失任务核对 `UNKNOWN/SUBMISSION_UNKNOWN`、原请求重放、换参 409、单次根提交和零结果/取消调用。
- A7-02：通过测试手动时钟检查任务过期前/等于/超过截止，使用公开 SDK `resource_probe.py` 分别查询 `resources/get` 与 `resources/get_claim`，确认任务 404 后原 Claim 仍占用，竞争者零入队，设备完成后才释放并由新任务接管。
- A7-03：覆盖普通读取零新增等待、并发显式刷新合并、取消回复延迟/拒绝/未知三种状态转换，以及 ActionServer 结果过期后 `UNKNOWN/RESULT_UNAVAILABLE` 且不重建句柄。

## P7-03 取消边界、同任务并发与精确释放

- A7-04：复用同候选 P4/P6 的发送前、Acquire 在途、授权后、入队后和自然完成竞争用例；新增真实三设备组合覆盖会话失联后的 `STOP_UNCONFIRMED` 在 Task Control 记录 404 后继续保留、竞争任务 `DEVICE_BUSY` 零入队、独立确认一次释放和替代会话任务成功。
- A7-05：三进程真实 Resource Manager/Device Manager/SDK 客户端在同一 task_id 上跨 Action UID 提交 G1/G2，核对引用计数 `2→1→0`、冲突 BUSY、后继 Claim 获准及迟到旧 Release 的幂等隔离；同 UID 与 Release 请求/回复丢失路径复用既有真实测试。

## P7-04 容量触顶与慢连接隔离

- A7-06：三轮各自使用全新站点，仅压满 Task Control 任务表、`navigation/navigate` Goal 表或 UAV-001 资源。压力源由独立 HTTP 客户端持续提交新 request_id；核对 A 可查询、原请求判重、取消受理，前两轮在压力未撤除时观测到停止确认、终态和原 Claim 释放；每轮收尾后新意图可再次完成。
- A7-07：两个真实页面连接同一 Gateway；只暂停慢连接的发送协程并填满有界队列，核对 1013 关闭、慢连接独立回收、快页面继续收到更新、HTTP 查询可用及 SDK 订阅仍为两项。重连后两页任务、结果和资源快照一致，注入较旧摘要不回退。
- 漏终态与资源失败：保持页面连接但丢掉目标任务的终态 LIVE，由普通任务列表轮询发现 `SUCCEEDED`，再读取同版本详情补齐结果且不调用 `refresh-result`；`resources/get` 单次失败时 ROBOT-001 显示 UNKNOWN、其他设备保留有效值，下一次成功查询恢复资源权威状态。

## P7-05 正常关闭与服务调用边界

- A7-08 正常关闭：Task Control 在结果等待已中断的活动任务存在时收到 SIGTERM，新意图返回 `SERVER_CLOSING`，原请求判重、GET/list、显式恢复等待仍可用，任务自然完成后完整退出且零取消；任务只剩 `UNKNOWN` 时上游可退出，下游 Device Manager 因活动 Goal 拒绝关闭且实体保持可用，Mock 完成后再次关闭成功并释放引用；真实浏览器退出后 Gateway 连接、发送协程与队列归零，远端任务继续完成。
- A7-09 实际角色 ACL：临时 mTLS 角色连接真实 Router，默认拒绝规则只允许 Gateway 读取设备与资源摘要并调用任务接口、Task Control 调用已登记设备动作、Device Manager 实际申请/核实/释放 Claim 和发布设备状态，以及受限身份访问隔离测试端点。交叉分支、异站、直接资源写入口、受限读取、无权回复与伪造事件均无业务副作用；合法读取在拒绝路径后仍可用。

## 失败定位与结果记录

出现失败时依次核对：`request_id` 判重、根 Goal 提交次数、`goal_id` 对应入队记录、Claim 的 Acquire/Release 序列、停止确认与资源快照。不得用 `EXECUTING`、反馈或页面缓存替代实际入队证据，也不得把超时直接视为设备已停止。

每个用例在记录中保留候选提交、变体、请求与任务标识、Goal/Claim、实际入队次数、控制调用增量、清理结果和对应 JUnit/截图位置。长测不在 PR 门禁内运行，只在固定候选上单独执行并归档。
