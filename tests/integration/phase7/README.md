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

## P7-01 无故障对照

P7-01 复用既有真实浏览器脚本，先用无故障路径证明观察与清理可核对：

- `e2e-real/full-flow.spec.ts`：正常导航入队一次，接受与释放使用同一 `goal_id`/`claim_id`，错系任务零入队、零资源访问。
- `e2e-real/cancel-conflict.spec.ts`：执行中取消只入队一次并确认停止，异任务冲突零入队且 `Acquire=BUSY`、无释放，后继任务可成功。
- `test_p701_observations.py`：用合成报告确认观察器会拒绝重复入队、释放兄弟 Claim 和兄弟引用静默丢失，避免产生假通过。

## 失败定位与结果记录

出现失败时依次核对：`request_id` 判重、根 Goal 提交次数、`goal_id` 对应入队记录、Claim 的 Acquire/Release 序列、停止确认与资源快照。不得用 `EXECUTING`、反馈或页面缓存替代实际入队证据，也不得把超时直接视为设备已停止。

每个用例在记录中保留候选提交、变体、请求与任务标识、Goal/Claim、实际入队次数、控制调用增量、清理结果和对应 JUnit/截图位置。长测不在 PR 门禁内运行，只在固定候选上单独执行并归档。
