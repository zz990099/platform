# 开发与协作入口

本仓库采用公开单仓。协作、GitHub MCP、SSH、PR 审查与合并规则以 [AGENTS.md](AGENTS.md) 为准，设计与验收以 [docs/README.md](docs/README.md) 为准。

## 本地环境

- Python 3.12（`.python-version` 固定为 `3.12.13`）
- uv `0.11.23`
- Buf `1.76.0`、protoc `3.20.3`（契约阶段使用）
- Docker Engine 与 Compose v2（隔离 Router 与后续部署使用）
- Node 18 与 pnpm（Web 阶段使用）

仓库工具版本记录在 [toolchain.lock.json](toolchain.lock.json)。先在宿主或固定镜像中安装工具，再在仓库根目录运行：

```bash
uv python install 3.12.13
uv sync --all-packages --locked
```

## 包边界

- `sdk/`：通信 SDK，仅依赖 Zenoh 与 Protobuf，不依赖 `utils/` 或业务内部包。
- `contracts/`：公开契约与标准生成物，不依赖 SDK、`utils/` 或业务内部包。
- `utils/`：建立在 SDK 之上的平台工具，不依赖业务服务或插件实现。
- 后续 `device_devkit/`、`task_devkit/` 是公开插件边界；业务服务不得把内部模块暴露成插件 API。

依赖方向由 `scripts/check_import_boundaries.py` 检查，并配有负例测试。

## 验证入口

```bash
set -euo pipefail
uv sync --all-packages --locked
uv sync --all-packages --locked
uv build --all-packages --wheel --out-dir .artifacts/phase1/wheels
git diff --exit-code -- uv.lock
uv run --locked pre-commit validate-config
uv run --locked pre-commit run --all-files --show-diff-on-failure
uv run --locked python scripts/check_negative_gates.py
bash scripts/run_coverage_checks.sh origin/main
python3 scripts/check_docs.py
docker compose -f infra/router/compose.yaml config --quiet
```

隔离 Router 配置位于 [infra/router/compose.yaml](infra/router/compose.yaml)，默认仅绑定宿主机回环地址。
`tests/conftest.py` 的 `isolated_router` 优先使用 `ZENOHD_BIN` 或本地 `.artifacts/toolchain/zenohd/bin/zenohd`，否则启动独立 Compose 项目；可用 `ROUTER_BACKEND=compose` 强制验证容器后端。`isolated_client` 与 `isolated_server` 分别启动独立 worker 进程，使用显式就绪文件确认已连接 Router，并在夹具退出时回收进程与临时目录。

包内单元测试放在 `sdk/tests/`、`contracts/tests/`、`utils/tests/`；跨进程用例放在 `tests/integration/`，故障注入放在 `tests/fault/`，并设置对应的 pytest marker。`tests/support` 会被加入子进程覆盖率的 `PYTHONPATH`，其中不得创建名为 `coverage.py` 的模块，否则会遮蔽 `coverage` 包。

覆盖率策略定义在 [coverage-policy.json](coverage-policy.json)，检查器为 `scripts/check_coverage.py`。`scripts/run_coverage_checks.sh` 收集并合并 pytest 及其 Python 子进程的覆盖率，生成 JUnit、JSON、XML 与门禁摘要。

## 变更流程

从最新 `origin/main` 建立短分支，只暂存本切片路径。通过本地 SSH key 推送，PR 的创建、审查、检查和合并只使用已配置的 GitHub MCP。每个 PR 使用 Squash and merge 并锁定已审查的完整 head SHA；合并后核验 `main` 的 push CI，再清理源分支。
