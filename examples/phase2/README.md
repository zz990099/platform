# Phase 2 独立安装与只读演示

本目录包含 Device Manager Phase 2 的公开插件探针、宿主只读示例和双配置 Mock 文件。脚本可复制到仓库外目录运行，只导入已安装的公开包，不导入 `tests`、Core 内部模块或仓库相对模块。

## 文件

- `plugin_probe.py`：只安装 SDK、common/device contracts、DevKit 与 Mock 五个 wheel。脚本通过 `command_platform.resources` / `command_platform.adapters` entry points 加载 Mock，实例化一个设备并检查目录、状态更新和 `mock/diagnostics` 事件；同时断言 Core、Resource/Task/Example contracts、工具、空间包、旧导入根与 runtime 不可导入。
- `host_round_trip.py`：在插件依赖上增加 resource contracts、runtime 与 Device Manager 后启动 `DeviceManagerRuntime`，通过 entry points 加载同一 Mock，执行空目录、双设备发现、固定 `ServiceClient` 查询、状态快照、诊断事件、离线、重连和 Action 写端点缺失检查。显式接收 `--endpoint` 与 `--config`。
- `device-manager.yaml`：两个共享总线和发现资源、两个 Mock Adapter 配置，对应 `UAV-001` 与 `UAV-002`。

## 从仓库外运行

先构建当前 workspace 制品：

```bash
uv build --all-packages --out-dir .artifacts/phase1/dist
```

插件环境只安装五个公开 wheel：

```bash
python -m venv /tmp/cp-phase2-plugin
source /tmp/cp-phase2-plugin/bin/activate
python -m pip install \
  <dist-dir>/command_platform_sdk-0.1.0-py3-none-any.whl \
  <dist-dir>/command_platform_common_contracts-0.1.0-py3-none-any.whl \
  <dist-dir>/command_platform_device_contracts-0.1.0-py3-none-any.whl \
  <dist-dir>/command_platform_device_devkit-0.1.0-py3-none-any.whl \
  <dist-dir>/command_platform_mock_adapter-0.1.0-py3-none-any.whl
python plugin_probe.py
```

宿主环境再安装 resource contracts、runtime 与 Device Manager wheel，并连接一个可达的 Zenoh 1.10.2 Router：

```bash
python -m pip install \
  <dist-dir>/command_platform_resource_contracts-0.1.0-py3-none-any.whl \
  <dist-dir>/command_platform_runtime-0.1.0-py3-none-any.whl \
  <dist-dir>/command_platform_device_manager-0.1.0-py3-none-any.whl
python host_round_trip.py \
  --endpoint tcp/127.0.0.1:7447 \
  --config device-manager.yaml
```

宿主示例不需要 action-utils、spatial、task/example contracts 或旧导入根，也不会创建 ActionServer 或调用设备写操作。

## 自动交付与跨进程验收

仓库内的完整检查建立三个仓库外隔离 venv（插件 wheel 根、宿主 wheel 根、宿主 sdist），清空 `PYTHONPATH`，从 wheel METADATA 解析声明的仓内闭包并执行 `pip check`，再校验归档成员、模块来源、entry points 和正常关闭：

```bash
uv run --locked python scripts/check_phase2_delivery.py \
  --dist-dir .artifacts/phase1/dist \
  --report .artifacts/phase2/independent-delivery.json
```

跨进程 D12 演示启动独立 Device Manager 子进程和独立探针子进程，使用显式 barrier 文件推进空列表、发现、路由切换、离线、LIVE 丢失、快照查询、重连和关闭：

```bash
uv run --locked pytest -q \
  tests/integration/device_manager/test_cross_process_demo.py
```

该演示不启动 Resource Manager，不开放设备写端点，不连接真实硬件或外部 MQTT Broker。
