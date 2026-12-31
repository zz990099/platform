# Phase 1 独立交付示例

这两个脚本都是单文件，可复制到仓库外目录运行。它们只导入已安装的 Python 包，不导入仓库测试夹具、Core 或相对路径模块，也不启动 Router。运行前需要有一个可达的 Zenoh 1.10.2 Router。在仓库检出环境可以用隔离配置启动本地回环端点 `tcp/127.0.0.1:7447`，随后仍应把脚本复制到仓库外运行：

```bash
docker compose -f infra/router/compose.yaml up -d
```

## 标准示例：SDK 与 example contracts

先只安装 SDK 与教学契约的本地制品：

```bash
python -m venv /tmp/cp-phase1-example
source /tmp/cp-phase1-example/bin/activate
python -m pip install \
  <dist-dir>/command_platform_sdk-0.1.0-py3-none-any.whl \
  <dist-dir>/command_platform_example_contracts-0.1.0-py3-none-any.whl
python standard_round_trip.py --endpoint tcp/127.0.0.1:7447
```

脚本依次完成 Ping Service、Telemetry LIVE 投递和 Compute Action 的反馈与结果，并输出一行 JSON。也可以把两个 wheel 路径替换为对应的 `.tar.gz` sdist。

## 抢占示例：只增加 action-utils

保持同一个虚拟环境与已安装的 SDK/example contracts，再安装 action-utils：

```bash
python -m pip install <dist-dir>/command_platform_action_utils-0.1.0-py3-none-any.whl
python preemptible_round_trip.py --endpoint tcp/127.0.0.1:7447
```

该脚本使用同一个 `ActionClient`、`ComputeSpec` 和五端点协议；只有服务端从普通 `ActionServer` 换成 `SimpleActionServer`。客户端先提交 A，再提交 B 触发已允许的抢占；A 以 `ABORTED / PREEMPTED` 收尾且首因为 `PREEMPT`，B 在 A 退出后执行一次并成功，同时执行峰值保持为 1。

完成仓库内 Router 验证后可执行 `docker compose -f infra/router/compose.yaml down` 清理服务。

## 版本清单

| 组件 | 版本 | 说明 |
|---|---|---|
| Python | 3.12.13 | 运行时 |
| `command-platform-sdk` | 0.1.0 | wheel 或 sdist |
| `command-platform-example-contracts` | 0.1.0 | 仅教学示例使用，不进入生产站点闭包 |
| `command-platform-action-utils` | 0.1.0 | 仅抢占示例需要；发行元数据只依赖 SDK |
| `command-platform-spatial` | 0.1.0 | 独立空间环境示例，不由 Phase 1 示例导入 |
| `eclipse-zenoh` | 1.10.2 | SDK 与示例的直接传输依赖 |
| `protobuf` | 7.37.1 | 生成消息运行时 |
| Zenoh Router | 1.10.2 | 外部运行前提，不属于 Python 包 |
| Hatchling | 1.33.0 | 仅构建 wheel/sdist 时使用 |

## 验证与限制

仓库的 `scripts/check_contract_install.py` 会在仓库外临时目录创建隔离虚拟环境，清空 `PYTHONPATH`，校验 11 个交付项目共 22 个 wheel/sdist 的类型标记、生成存根与协议源。每个契约域分别从 wheel 和重建 sdist 的 wheel 验证往返及 Pyright 正反例；多域安装按正、逆序执行并验证 RECORD 所有权和叶子卸载重装；通信、空间、Resource Manager、Web Gateway 环境均按声明依赖独立安装，随后依次运行上述两个示例，并输出不含本机绝对路径的制品 SHA-256 与模块来源清单。

示例使用单用户、内存运行态和 Mock 计算；不包含重启恢复、持久化、自动发布、真实设备连接、复杂调度或前端插件。范围边界见[延期清单](../../docs/stage1/design/02.deferred.md)，协议与接口见[Phase 1 设计](../../docs/stage1/design/01.phase1-communication-sdk.md)。
