# Task Control 插件示例

本目录提供不依赖 Task Control Core 的第三方任务插件示例。`example_plugin/` 通过 `command_platform.tasks` entry point 注册 `ExampleMoveToTask`，只依赖公共 SDK、device/builtin-task contracts 与 Task DevKit，并与内置 `move_to` 共享 `navigation/navigate` 的 Action 契约。

插件只负责同步校验业务参数和构造根 `NavigateGoal`；任务身份、下游提交、取消与资源仲裁分别由后续 Task Control 和 Device Manager 负责。

## 启动 Task Control

内置 `move_to` 已通过 wheel entry point 安装时，可从仓库根目录启动：

```bash
uv run --locked python -m task_control \
  --config examples/task_control/mock.yaml \
  --ready-file .artifacts/task-control-ready.json
```

配置只包含 Router endpoint 与 `task_control.max_tasks`、`task_control.result_timeout`。`result_timeout` 是停止跟踪后的记录保留秒数，不是单个任务执行期限；提交、取消与结果等待的通信期限由实现内部常量控制。

## 关闭与四进程验收

收到 `SIGINT` 或 `SIGTERM` 后，进程立即停止接纳新意图，但保留已有请求的重放、查询、取消和显式刷新入口。仍有活动任务时不会关闭 Node，也不会自动取消任务；活动任务得到终态后，后台清理任务退出，再由进程关闭 Node 和自有 Session。仅剩 `UNKNOWN` 记录时允许关闭。

四进程验收使用独立 Resource Manager、Device Manager、Task Control 与 SDK 探针，并通过显式屏障文件覆盖接纳、Mock 入队、停止确认、结果回复、提交未知、结果超时、事件丢失、容量/保留期与受控关闭：

```bash
uv run --locked pytest -q tests/integration/task_control tests/fault/task_control
```

## 本地构建与隔离验证

从仓库根目录运行：

```bash
uv build --wheel --out-dir .artifacts/phase5/example-plugin examples/task_control/example_plugin
uv run --locked python scripts/check_task_plugin_delivery.py \
  --report .artifacts/phase5/task-plugin-delivery.json \
  --require-clean
```

交付检查会先为外部插件 wheel 单独建立无宿主环境并构造 Goal；随后在无 Core 的插件宿主通过 entry points 同时加载内置和外部定义，并在 Task Control 宿主运行后卸载外部插件、以新进程重启，确认内置类型与共享 Action 契约保持有效。宿主 wheel 与 sdist 环境都按声明依赖闭包检查并执行 `pip check`。

相关设计与记录见 [Task Control 设计](../../docs/stage1/design/05.task-control.md) 与 [Phase 5 实施记录](../../docs/stage1/records/phase5/05.phase5-record.md)。
