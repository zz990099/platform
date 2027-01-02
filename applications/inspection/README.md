# Inspection 独立示例

本目录是 Stage 2 Phase 1/2 建立、Phase 3 迁移到标准设备插件的独立业务示例，不向通用行为树库、SDK 或平台公共协议增加 inspection 字段。

- `contracts/` 发布 `command-platform-inspection-contracts`，提供 `command_platform.inspection.v1` 的 `InspectionGoal`、反馈、结果和 `inspection/execute` 公开 `ActionSpec`。Goal 的 `behavior_tree_url` 可显式指定 Server 文件系统内的绝对 XML 入口。
- `server/` 发布 `command-platform-inspection-server`，提供 `InspectionServer` 与 `inspection-server` 命令。构造时不读取 XML；每次 Goal 在 `on_goal` 将本次数据写入 Blackboard。非空 `goal.behavior_tree_url` 优先，其次使用构造参数 `default_xml` / CLI `--xml`，两者都未提供时才通过已装配注册表组装原代码树 `NodePlan`；显式非空路径加载失败不会回退默认 XML。
- 示例显式依赖 `command-platform-device-bt-nodes`，由安装的 `device` Entry Point 提供正式 `Navigate`、`GetLimits` 与 `WaitDeviceState`。Server 自身只保留 `SubTree` 所需的 `Position`、`NavigateFeedback`、`NavigateResult` 短类型登记，不再手工声明 Navigate 标签或私有 ActionNode；未装配设备插件时，代码树与 XML 都会明确报未知 `Navigate`。
- 默认 XML 随 Server wheel/sdist 打包为 `inspection_server/inspection-tree.xml`，用两个命名 `SubTree` 保持每段独立局部命名空间，并在每段 `<Navigate>` 上显式绑定 `feedback` 与 `result` 输出。`tests/fixtures/phase2/inspection_xml/nested_two_leg.xml` 提供更深层嵌套、速度为 `1.25 m/s` 的另一棵树，使两个并发 Goal 各自选择 XML 的结果可从 Mock 命令直接区分。
- 根 Goal 的 `first` 必填，`second` 存在时形成两段 `navigation/navigate` 调用；省略 `second` 时使用同一个 Server 的单叶变体。每个子 Goal 都保留根 `TaskHeader.task_id`，由 SDK 生成独立子 Goal ID。
- 根反馈只公开已完成段数、当前段剩余距离与当前目标；根结果只公开是否完成、完成段数、最后位置与失败诊断，不暴露树运行状态。

## 配置

默认配置随 wheel 打包为 `inspection_server/inspection-server.json`：

```json
{
  "cleanup_timeout_s": 5.0,
  "max_concurrent_goals": 4,
  "max_goals": 16,
  "navigation_speed_mps": 1.0,
  "result_timeout_s": 60.0,
  "tick_period_ms": 25
}
```

`--config` 可以指向仓库外的 JSON 文件；字段集合或正数/有限数约束会在启动前校验，`max_goals` 必须大于 `max_concurrent_goals`。

`Navigate` 的提交、结果等待与就绪轮询由设备领域标准工厂固定配置（默认 5 秒提交、60 秒结果等待、10 ms 就绪轮询）；代码与 XML 不再保留单独的导航超时配置。

## 仓库外安装与启动

下列命令从已安装候选开始，在仓库外的空目录执行。venv 只安装公开发行包，不设置 `PYTHONPATH`：

```bash
python3 -m venv /tmp/inspection-venv
uv pip install --python /tmp/inspection-venv/bin/python \
  /path/to/dist/command_platform_sdk-0.1.0-py3-none-any.whl \
  /path/to/dist/command_platform_common_contracts-0.1.0-py3-none-any.whl \
  /path/to/dist/command_platform_device_bt_nodes-0.1.0-py3-none-any.whl \
  /path/to/dist/command_platform_device_contracts-0.1.0-py3-none-any.whl \
  /path/to/dist/command_platform_behavior_tree-0.1.0-py3-none-any.whl \
  /path/to/dist/command_platform_inspection_contracts-0.1.0-py3-none-any.whl \
  /path/to/dist/command_platform_inspection_server-0.1.0-py3-none-any.whl
cd /tmp
/tmp/inspection-venv/bin/inspection-server \
  --endpoint tcp/127.0.0.1:7447 \
  --xml /tmp/inspection-venv/lib/python3.12/site-packages/inspection_server/inspection-tree.xml \
  --ready-file /tmp/inspection-ready.json
```

省略 `--xml` 时 Server 使用标准 `Navigate` 工厂构造的代码树；指定后只把它作为未显式选择 XML 的 Goal 默认值。也可先对 server/contracts 的 `.tar.gz` 执行 `uv build --wheel --out-dir /tmp/rebuild <sdist>`，再安装重建 wheel。`scripts/check_inspection_delivery.py` 会分别验证原 wheel 与 sdist 重建 wheel 中的 XML 资源、七个公开 workspace 依赖闭包（含设备行为树插件）、`InspectionGoal.behavior_tree_url`、CLI `--xml`、无业务 Core，以及在仓库外启动后根 Action 可见。示例环境不需要 Device Manager、Resource Manager、Mock Adapter 或 Task Control 的源码或发行包。

## 对接现有设备执行环境

要实际产生两段 Mock 导航，由部署方另起现有 Resource Manager、包含 Mock Adapter 的 Device Manager 与隔离 Router；这些进程提供公开的 `navigation/navigate`。本示例只作为业务根 Action Server 连接同一 Router：

1. 客户端向 `inspection/execute` 提交带 `header.task_id`、`device_id`、`first` 和可选 `second` 的根 Goal；可信内部调用可另带 `behavior_tree_url`。
2. Server 依次调用 `navigation/navigate`；两段分别产生独立子 Goal，沿用根 `task_id`。
3. Resource Manager 和 Device Manager 按现有协议核对 Claim。冲突或执行失败使树失败，根返回 `ABORTED` 和 `completed=false` 的业务结果；标准绑定不暴露私有 ActionNode 诊断，未形成有效 `NavigateResult` 的导航失败统一映射为 `NAVIGATION_FAILED`，取消仍映射为 `CANCELED`。
4. `SIGINT` 或 `SIGTERM` 通过公开关闭接口退出；有未终态 Goal 时仍按 SDK 关闭约束处理。

仓内正式验证入口：

```bash
uv run --locked pytest -q \
  applications/inspection/contracts \
  applications/inspection/server \
  tests/integration/stage2/phase1 \
  tests/integration/stage2/phase2
uv run --locked python scripts/check_inspection_delivery.py \
  --dist-dir .artifacts/phase1/dist \
  --report .artifacts/stage2/phase1/inspection-delivery.json \
  --require-clean
```
