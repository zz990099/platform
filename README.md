# command_platform

本仓库是指控调度平台的公开单仓，统一维护源码、契约、测试、设计、实施方案和验收记录。

| 阶段 | 当前状态 |
|---|---|
| Stage 1 | Phase 0–8 工程实现完成；本机单容器部署、本机浏览器访问与三台 Mock 设备验收通过。原完整 Phase 8 外场交付项（离线空缓存、真实异机、独立人员签收）尚未执行。 |
| Stage 2 | Phase 0–8 设计已冻结、实施方案及联合自审已完成（62 个计划 PR、209 组正式验收）。Phase 0、Phase 1、Phase 2 PASS；Phase 3 的 P2-3-01–04 已合并且 A2-3-01–14 PASS，P2-3-05 候选实现与 A2-3-15–18 验证完成，待 PR 合并；Phase 4–8 尚未开始，Stage 2 最终验收尚未完成。 |
| Stage 3 | 仅登记后续增强，不属于 Stage 2 实施范围。 |

## 文档入口

- [文档总索引与规范优先级](docs/README.md)
- Stage 1：[阶段索引](docs/stage1/README.md) · [总体设计](docs/stage1/design/00.overview.md) · [本机 Mock 验收与联合审查](docs/stage1/records/reviews/01.joint-review.md) · [Phase 0 实测](docs/stage1/records/phase0/00.phase0-validation.md)
- Stage 2：[阶段索引](docs/stage2/README.md) · [总体设计](docs/stage2/design/00.overview.md) · [路线和阶段门禁](docs/stage2/00.roadmap.md) · [Phase 0 重构实施方案](docs/stage2/implementation/00.phase0-repository-restructure.md) · [Phase 8 冻结设计](docs/stage2/design/13.phase8-reliability-and-delivery.md) · [Phase 8 实施方案](docs/stage2/implementation/08.phase8-reliability-and-delivery.md) · [全期联合自审](docs/stage2/records/reviews/21.phase8-implementation-joint-review.md)
- Stage 3：[增强清单](docs/stage3/00.enhancements.md)
- [工程协作规则](AGENTS.md) · [开发与验证入口](CONTRIBUTING.md) · [本地开发指南](docs/development/00.repository-setup.md)

当前主分支已完成 Stage 2 Phase 0、Phase 1、Phase 2，以及 Phase 3 切片 P2-3-01–04 的合入；P2-3-01 完成显式 Descriptor Action 绑定与标准 Action 生命周期，P2-3-02 完成显式 Service 调用与共享 `NodeRuntime`，P2-3-03 完成 WaitEvent/PublishEvent、短生命周期订阅与固定 UID Publisher 复用，P2-3-04 完成独立资源领域 WithResource 插件、受信站点注入、逐次完整 Claim 与清理核实，PR #87–#90 均已合并且 A2-3-01–14 闭环。P2-3-05 候选已交付可安装设备节点插件、真实多写方 ACL 与 Claim 联调、Inspection 手写示例迁移和双官方插件加第三方 Event/自定义节点的隔离交付矩阵；Phase 4–8 尚未开工，Stage 2 最终验收尚未完成。文档合入、候选自测或单个 PR 合并不等于后续阶段放行或产品验收；现行实施进度以 [Stage 2 索引](docs/stage2/README.md)与各 Phase 实际记录为准。

## 快速验证（当前 Stage 1 代码基线）

先按 [开发与验证入口](CONTRIBUTING.md#验证入口)执行锁定环境、实际 base SHA 检查、全量质量门禁与独立制品验证，再执行对应阶段专项检查。避免使用旧产物目录或把规划中的 Stage 2 路径当成当前代码。

## Stage 1 当前实现与验收状态

- Phase 0：Z1–Z3 通过；Z4 原共用查询入口未通过，摘要与详情双入口方案已落地，正式服务链路已在 P3-04/A7-09 复验。
- Phase 1：PR01–PR11 已完成统一质量门禁、标准生成契约、Node/UID、Service、LIVE、Action、`SimpleActionServer`、有界运行与访问控制，以及 SDK、六个领域/示例契约、action-utils 与 spatial 九包 wheel/sdist 独立安装和示例交付。[独立交付示例](examples/phase1/README.md)可从仓库外目录复制运行。
- Phase 2：P2-01–P2-06 已完成公共几何/设备/导航契约、DevKit/Core/Mock 包边界、静态 `FrameGraph`、插件加载、共享发现、统一只读 Service/LIVE、全局设备索引与状态快照，以及 SDK、common/device/resource 契约、DevKit、Device Manager、Mock 与 runtime 八包 wheel/sdist 独立交付和双进程 D12 演示。[Phase 2 独立示例](examples/phase2/README.md)可从仓库外复制运行。
- Phase 3：P3-01–P3-04 已完成五项资源 Service 契约与绑定、单进程内存仲裁、Withdraw/保留期/到期清理、Node 运行时、独立进程入口、mTLS/ACL 分离入口和多进程故障验收。[Resource Manager 示例](examples/resource_manager/README.md)提供配置与启动方式。
- Phase 4：P4-01–P4-04 已实现统一 ActionServer 绑定、设备路由与参数检查、精确 Claim 申请/取消/条件释放、Mock 原始 Frame 导航、会话边界、协作停止与人工确认，以及真实 Resource Manager/Device Manager/测试客户端三进程仲裁、同任务多端点并发、跨任务互斥、跨进程故障注入和双设备并发（A4-01–A4-10）；代码与多进程验证已闭环。
- Phase 5：P5-01–P5-06 已实现公共任务消息与绑定、Task DevKit、`TaskRegistry`、内置 `MoveToTask`、独立插件交付验证、任务记录与幂等登记、容量和回收、唯一根 Action 跟踪、提交未知、取消竞争、结果等待与显式刷新、Node 进程装配、五个 Service、`tasks/state` 事件与受控关闭，以及四进程真实仲裁、故障注入、手动时钟和 A5-01–A5-12 回归。
- Phase 6：P6-01–P6-09 已完成 `web_gateway` 公共模型/Protobuf 编解码、静态 Frame 与 Gateway 配置、有界设备/资源聚合、10 个 HTTP 操作、`WS /api/v1/events` 有界广播与慢连接隔离、React/TypeScript 工作台完整交互、真实三设备站点、浏览器断线重连、故障/指标和 G01–G08/W01–W12 验收。
- Phase 7：P7-01–P7-06 已完成并合并；A7-01–A7-09 取得同候选 PASS 证据，A7-10 的进程站点 3600 秒双页面三设备运行已通过。Stage 1 Phase 8 曾保留交付镜像级 A7-10 缺口；Stage 2 P2-0-06 已在 `0.1.0-p2006` 最终候选镜像上完成 3600 秒复验并保留独立证据。
- Phase 8：P8-01–P8-06 已交付；最近本机阶段实测候选为 `a2f937504063186d4b97eef98e006bb962ac72ab`。当前阶段（本机单容器部署、本机浏览器访问、三台 Mock 设备）验收 PASS；原完整外场项 A8-01、真实异机 A8-03/A8-06、A8-08 未执行且不属于当前阶段，不能表述为外场验收通过。
- 仓库预检：已完成，后续工程改动均通过短分支与 PR 合并。

## Stage 1 本机 Mock 站点

当前阶段使用 `deploy/mock/` 构建并部署单机 Mock 站点。安装、启动、演示和停站见 [部署说明](deploy/mock/README.md) 与 [操作说明](deploy/mock/guide/operations.md)；默认访问地址为 `http://127.0.0.1:8080`。容器内查看 Supervisor 进程时必须使用包内配置：

```bash
docker compose --env-file .env -f compose.yaml exec -T command-platform \
  /usr/bin/supervisorctl -c /etc/command-platform/supervisord.conf status </dev/null
```
