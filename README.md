# command_platform

本仓库是指控调度平台的公开单仓，用于统一保存设计、Phase 0 技术验证、Phase 1–8 实施方案、源码、契约与测试。仓库已完成 Phase 0–8 工程实现；当前阶段已完成本机单容器部署、本机浏览器访问与三台 Mock 设备验收。原完整 Phase 8 外场交付项（断网空缓存 Ubuntu 22.04、真实异机、独立人员签收）作为后续扩展验收保留，尚未执行。

## 文档入口

- [文档总索引](docs/README.md)
- [公开单仓与 VS Code 本地开发指南](docs/development/1.0.repository-setup.md)
- [Phase 1 工程基础与通信 SDK 实施方案](docs/development/1.phase1-implementation.md)
- [Phase 0 技术验证报告](docs/records/phase0/0.phase0-validation.md)
- [第一阶段 Phase 0–8 联合审查](docs/records/stage1/1.10.stage1-joint-review.md)
- [工程协作规则](AGENTS.md)
- [开发与验证入口](CONTRIBUTING.md)
- [Phase 1 实施记录](docs/records/phase1/1.phase1-record.md)

设计与验收以 `docs/` 为准。根目录提供项目入口、协作规则、锁定的 workspace 配置及可在 CI 复用的验证入口。

## 快速验证

```bash
uv sync --all-packages --locked
uv run --locked pre-commit run --all-files --show-diff-on-failure
uv run --locked python scripts/check_negative_gates.py
uv run --locked python scripts/check_protos.py origin/main
uv run --locked python scripts/check_contract_type_gates.py
uv build --all-packages --out-dir .artifacts/phase1/dist
uv run --locked python scripts/check_contract_install.py \
  --dist-dir .artifacts/phase1/dist
uv run --locked python scripts/check_phase2_delivery.py \
  --dist-dir .artifacts/phase1/dist
bash scripts/run_coverage_checks.sh origin/main
python3 scripts/check_docs.py
docker compose -f infra/router/compose.yaml config --quiet
```

## 当前状态

- Phase 0：Z1–Z3 通过；Z4 原共用查询入口未通过，摘要与详情双入口方案已落地，正式服务链路已在 P3-04/A7-09 复验。
- Phase 1：PR01–PR11 已完成统一质量门禁、标准生成契约、Node/UID、Service、LIVE、Action、`SimpleActionServer`、有界运行与访问控制，以及三包 wheel/sdist 独立安装和示例交付。[独立交付示例](examples/phase1/README.md)可从仓库外目录复制运行。
- Phase 2：P2-01–P2-06 已完成公共几何/设备/导航契约、DevKit/Core/Mock 包边界、静态 `FrameGraph`、插件加载、共享发现、统一只读 Service/LIVE、全局设备索引与状态快照，以及五包 wheel/sdist 独立交付和双进程 D12 演示。[Phase 2 独立示例](examples/phase2/README.md)可从仓库外复制运行。
- Phase 3：P3-01–P3-04 已完成五项资源 Service 契约与绑定、单进程内存仲裁、Withdraw/保留期/到期清理、Node 运行时、独立进程入口、mTLS/ACL 分离入口和多进程故障验收。[Resource Manager 示例](examples/resource_manager/README.md)提供配置与启动方式。
- Phase 4：P4-01–P4-04 已实现统一 ActionServer 绑定、设备路由与参数检查、精确 Claim 申请/取消/条件释放、Mock 原始 Frame 导航、会话边界、协作停止与人工确认，以及真实 Resource Manager/Device Manager/测试客户端三进程仲裁、同任务多端点并发、跨任务互斥、跨进程故障注入和双设备并发（A4-01–A4-10）；代码与多进程验证已闭环。
- Phase 5：P5-01–P5-06 已实现公共任务消息与绑定、Task DevKit、`TaskRegistry`、内置 `MoveToTask`、独立插件交付验证、任务记录与幂等登记、容量和回收、唯一根 Action 跟踪、提交未知、取消竞争、结果等待与显式刷新、Node 进程装配、五个 Service、`tasks/state` 事件与受控关闭，以及四进程真实仲裁、故障注入、手动时钟和 A5-01–A5-12 回归。
- Phase 6：P6-01–P6-09 已完成 `web_gateway` 公共模型/Protobuf 编解码、静态 Frame 与 Gateway 配置、有界设备/资源聚合、10 个 HTTP 操作、`WS /api/v1/events` 有界广播与慢连接隔离、React/TypeScript 工作台完整交互、真实三设备站点、浏览器断线重连、故障/指标和 G01–G08/W01–W12 验收。
- Phase 7：P7-01–P7-06 已完成并合并；A7-01–A7-10 均取得同候选 PASS 证据。A7-10 使用最终交付镜像完成 3600 秒双页面三设备混合运行，保留期清理后活动任务、Claim 与连接归零。
- Phase 8：P8-01–P8-06 已交付；最近本机阶段实测候选为 `a2f937504063186d4b97eef98e006bb962ac72ab`。当前阶段（本机单容器部署、本机浏览器访问、三台 Mock 设备）验收 PASS；原完整外场项 A8-01、真实异机 A8-03/A8-06、A8-08 未执行且不属于当前阶段，不能表述为外场验收通过。
- 仓库预检：已完成，后续工程改动均通过短分支与 PR 合并。

## 本机 Mock 站点

当前阶段使用 `deploy/mock/` 构建并部署单机 Mock 站点。安装、启动、演示和停站见 [部署说明](deploy/mock/README.md) 与 [操作说明](deploy/mock/guide/operations.md)；默认访问地址为 `http://127.0.0.1:8080`。容器内查看 Supervisor 进程时必须使用包内配置：

```bash
docker compose --env-file .env -f compose.yaml exec -T command-platform \
  /usr/bin/supervisorctl -c /etc/command-platform/supervisord.conf status </dev/null
```
