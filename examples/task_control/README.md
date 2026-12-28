# Task Control 插件示例

本目录提供不依赖 Task Control Core 的第三方任务插件示例。`example_plugin/` 通过 `command_platform.tasks` entry point 注册 `ExampleMoveToTask`，只依赖公共 SDK、契约与 Task DevKit，并与内置 `move_to` 共享 `navigation/navigate` 的 Action 契约。

插件只负责同步校验业务参数和构造根 `NavigateGoal`；任务身份、下游提交、取消与资源仲裁分别由后续 Task Control 和 Device Manager 负责。

## 启动 Task Control

内置 `move_to` 已通过 wheel entry point 安装时，可从仓库根目录启动：

```bash
uv run --locked python -m task_control \
  --config examples/task_control/mock.yaml \
  --ready-file .artifacts/task-control-ready.json
```

配置只包含 Router endpoint 与 `task_control.max_tasks`、`task_control.result_timeout`。`result_timeout` 是停止跟踪后的记录保留秒数，不是单个任务执行期限；提交、取消与结果等待的通信期限由实现内部常量控制。

## 本地构建与隔离验证

从仓库根目录运行：

```bash
uv build --wheel --out-dir .artifacts/phase5/example-plugin examples/task_control/example_plugin
uv run --locked python scripts/check_task_plugin_delivery.py \
  --report .artifacts/phase5/task-plugin-delivery.json \
  --require-clean
```

交付检查会在仓库外分别建立仅插件和宿主两个隔离 venv：仅插件环境必须没有 Task Control、Device Manager、Resource Manager 或 Mock 依赖；宿主环境通过同一插件 wheel 的 entry points 加载两个定义，并确认同一 Action UID 只有一个已校验契约。

相关设计与记录见 [Task Control 设计](../../docs/design/1.5.task-control.md) 与 [Phase 5 实施记录](../../docs/records/phase5/5.phase5-record.md)。
