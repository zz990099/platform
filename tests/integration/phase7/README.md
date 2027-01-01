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
PHASE7_SOAK_OUTPUT_DIR=.artifacts/phase7/p7-06-a7-10 \
uv run --locked pytest -q tests/integration/phase7/test_mixed_run.py \
  -m phase7_soak --junitxml=.artifacts/phase7/p7-06-a7-10/mixed-run.xml
```

正式运行必须从干净候选提交启动，输出目录必须在开始前不存在或为空。控制端固定
3600 秒真实观察窗口，不接受缩短时长开关；`PHASE7_SOAK_OUTPUT_DIR` 只改变证据位置。
同一文件还包含不标记 `phase7_soak` 的真实时钟夹具测试，以及 12 个五分钟分段完备性的
合成负例，二者进入常规覆盖率作业。

## 夹具与配置来源

- `tests/integration/phase7/conftest.py` 的 `phase7_site` 复用 `tests/support/phase6_site.py`，为每次运行分配独立临时目录、回环端口、Router 和三设备服务。
- 站点样本来自 `tests/fixtures/web/site/`；初始保留期为 60 秒，正常站点容量为 `max_tasks=64`。P7-01 不修改这些生产默认值。
- 每次启动在临时目录写入脱敏 `run.json`，记录候选提交、工作树状态、Python 实际版本、锁定工具链和测试参数，不保存本机路径、令牌或私钥。
- `observations.py` 只解析脱敏报告中的本轮入队、资源事件、活动引用、停止请求、待核实 Claim 和关闭状态，并转换为明确断言。
- P7-02 的测试专用能力包括 Task Control 手动时钟、ActionServer 虚拟结果时钟与 `TAG_CANCEL_REPLY_UNKNOWN=19`；这些开关只在测试 worker 中启用，生产服务不接受测试参数。
- `site_driver.py` 统一 P7 HTTP、控制文件和时钟助手；A7-05 复用 Phase 4 三进程夹具，新增 `a7_05_dual_claims` 客户端场景。
- P7-04 可通过 `phase7_site` 设置 `task_control_max_tasks`、`action_max_goals`、`gateway_metrics`、`gateway_faults` 与 `queue_capacity`；`phase6_site_worker.py --action-max-goals` 通过正式 DeviceManagerConfig 设置测试进程容量，不再覆盖 SDK 创建参数，`phase6_gateway_worker.py --faults` 只提供慢连接发送暂停、漏终态和单次资源查询失败，生产入口不增加调试接口。
- P7-05 复用 `phase7_site` 和 `Phase6Site` 的测试进程控制方法。`phase6_site_worker.py` 的 `attempt-close` 只在测试进程直接调用真实 `DeviceManagerRuntime.close()` 并记录拒绝或成功；A7-09 使用临时 mTLS CA、角色证书和默认拒绝 ACL，不提交凭据，不改变正式服务入口。
- P7-06 的 `phase7_site(real_time=True)` 向 Device Manager 与 Task Control 测试 worker 传入 `--real-clock`：Mock 使用进程单调时钟和 `asyncio.sleep`，不启动虚拟推进命令，不启用故障注入或虚拟 Action 时钟。A7-10 使用正常配置 `max_tasks=64`、结果/资源保留 60 秒和 Gateway 队列 128；真实时间、页面交互和清理步骤不得替换为缩短时长或拼接短跑。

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

- A7-04：复用同候选 P4/P6 的发送前、Acquire 在途、授权后、入队后和自然完成竞争用例；当前 Stage 2 语义下，会话失联使处理器协程退出后按原 Claim 精确 Release，Task Control 记录过期不改变已释放事实，后继任务可进入设备并由新会话完成；同一任务的兄弟 Claim 仍独立保留。
- A7-05：三进程真实 Resource Manager/Device Manager/SDK 客户端在同一 task_id 上跨 Action UID 提交 G1/G2，核对引用计数 `2→1→0`、冲突 BUSY、后继 Claim 获准及迟到旧 Release 的幂等隔离；同 UID 与 Release 请求/回复丢失路径复用既有真实测试。

## P7-04 容量触顶与慢连接隔离

- A7-06：三轮各自使用全新站点，仅压满 Task Control 任务表、`navigation/navigate` Goal 表或 UAV-001 资源。压力源由独立 HTTP 客户端持续提交新 request_id；核对 A 可查询、原请求判重、取消受理，前两轮在压力未撤除时观测到停止确认、终态和原 Claim 释放；每轮收尾后新意图可再次完成。
- A7-07：两个真实页面连接同一 Gateway；只暂停慢连接的发送协程并填满有界队列，核对 1013 关闭、慢连接独立回收、快页面继续收到更新、HTTP 查询可用及 SDK 订阅仍为两项。重连后两页任务、结果和资源快照一致，注入较旧摘要不回退。
- 漏终态与资源失败：保持页面连接但丢掉目标任务的终态 LIVE，由普通任务列表轮询发现 `SUCCEEDED`，再读取同版本详情补齐结果且不调用 `refresh-result`；`resources/get` 单次失败时 ROBOT-001 显示 UNKNOWN、其他设备保留有效值，下一次成功查询恢复资源权威状态。

## P7-05 正常关闭与服务调用边界

- A7-08 正常关闭：Task Control 在结果等待已中断的活动任务存在时收到 SIGTERM，新意图返回 `SERVER_CLOSING`，原请求判重、GET/list、显式恢复等待仍可用，任务自然完成后完整退出且零取消；任务只剩 `UNKNOWN` 时上游可退出，下游 Device Manager 因活动 Goal 拒绝关闭且实体保持可用，Mock 完成后再次关闭成功并释放引用；真实浏览器退出后 Gateway 连接、发送协程与队列归零，远端任务继续完成。
- A7-09 实际角色 ACL：临时 mTLS 角色连接真实 Router，默认拒绝规则只允许 Gateway 读取设备与资源摘要并调用任务接口、Task Control 调用已登记设备动作、Device Manager 实际申请/核实/释放 Claim 和发布设备状态，以及受限身份访问隔离测试端点。交叉分支、异站、直接资源写入口、受限读取、无权回复与伪造事件均无业务副作用；合法读取在拒绝路径后仍可用。

## P7-06 A7-10 真实连续混合运行

- `test_mixed_run.py -m phase7_soak` 启动真实 Router、三设备服务、Gateway 和两个独立 Playwright 页面。控制端使用服务单调时钟，连续观察满 3600 秒；禁止虚拟 tick、故障注入和缩短时长参数。
- 原已验收候选使用 SDK 默认 `max_goals=64`、终态结果保留 3600 秒。Device Manager 收尾修复后正常默认配置为 4096 条 / 3600 秒（见[设备设计](../../../docs/stage1/design/03.device-manager.md)）；保留 A7-10 每 5 分钟一轮的业务观察节奏：在约 0、60、120、180、240 秒依次投放成功导航、取消、冲突持有、冲突检查和再次导航，共 60 个观察 Goal，加预热 1 个。该场景不代表容量上限或更高吞吐已验收。Phase 7 Task Control 测试 worker 用速度 0.11–0.29 m/s 编码故障标签 1–19，长测必须避开该区间；冲突持有固定使用 0.5 m/s 和 42 米径向目标，约 84 秒完成，使 60 秒后的冲突检查仍在执行期，其他操作使用 1.0/1.5 m/s。不能用短周期突发负载把正常运行打满容量或误触测试故障。
- 主页面在 map1 观察 UAV/ROBOT/DOG，随后通过真实表单反复执行：导航成功、执行中取消、异任务冲突零入队并允许原任务完成、释放后的重新获准。选点先“显示全部”并点击空白象限，再填写精确目标 X/Y，避免点击中心命中设备图标。
- 第二页独立连接 Gateway，循环执行正常接收、暂缓服务端到页面帧的转发后恢复，以及断开并重连；每轮查看活动任务，核对 revision 不回退且额外任务 POST 为 0。
- 控制端每 60 秒记录任务、资源、Gateway 队列/连接、站点进程与浏览器进程树 CPU/RSS，写入 `samples.csv`；浏览器与控制端共同写入 `events.jsonl`，并生成 `run.json`、`browser-result.json`、`browser-junit.xml`、`playwright.log`、失败 trace/截图、服务日志和 `summary.md`。
- 停止新负载并关闭页面后，等待真实 60 秒保留期并通过正常读取触发 Task Control 与 Resource Manager 清理；核对 12 个五分钟分段均覆盖五类业务完成、冲突零入队、精确 Claim 释放、活动/待核实 Claim 0，以及 Gateway 活动连接、发送任务和待发帧归零。

## 失败定位与结果记录

出现失败时依次核对：`request_id` 判重、根 Goal 提交次数、`goal_id` 对应入队记录、Claim 的 Acquire/Release 序列、停止确认与资源快照。不得用 `EXECUTING`、反馈或页面缓存替代实际入队证据，也不得把超时直接视为设备已停止。

每个用例在记录中保留候选提交、变体、请求与任务标识、Goal/Claim、实际入队次数、控制调用增量、清理结果和对应 JUnit/截图位置。长测不在 PR 门禁内运行，只在固定候选上单独执行并归档。
