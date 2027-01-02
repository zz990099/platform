# command_platform 工程协作规则

适用于整个仓库。使用中文汇报。先确认用户本次授权范围，单独的分析、预检或审查任务不得自行扩大为实施、提交或合并。

## GitHub 操作

1. 所有 GitHub 平台操作只使用本地 Codex 已配置的 GitHub MCP。按当前会话实际工具发现服务与能力，先用只读操作核对登录主体、仓库全名、数字 ID 和目标分支。多个服务指向不同身份时不得猜测。不要读取配置中的令牌。
2. 仓库信息、权限、分支规则、Issue、PR、审查、Actions、检查日志、合并和结果回查均只通过 GitHub MCP 完成。禁止安装、调用或回退到 gh、gh api 或其他 REST/HTTP 客户端。不得用 MCP 远程文件写入模拟本地 Git push。
3. Git 网络操作只使用本仓库配置的本地 SSH key。fetch、pull、push 和远端引用核对通过 SSH remote 完成，实际使用前核对 origin 的读取与推送地址和 SSH 身份均为 GITHUB_LOGIN。私钥、本机路径和 SSH 细节只留在仓库本地 Git 配置或本机 SSH agent，不改全局 SSH 配置，不写入公开文件、提交或报告。
4. MCP 未连接、缺少所需工具、PAT scope/资源权限不足或返回不完整时，记录具体缺口并暂停依赖该能力的步骤，向用户说明需要补齐的最小 MCP/PAT 权限。不得切换工具、账号或权限绕过，不得用 gh、gh api、浏览器登录或直接 HTTP 请求替代。认证不符、权限拒绝和分支保护不得绕过。写入超时先通过 MCP 回查状态，无法确定是否成功时暂停该写入，避免重复 PR、评论或合并。
5. 只允许 Squash and merge。只能使用能同时明确指定 squash 和已审 head 完整 SHA 的 MCP 合并工具，并按实际参数定义传值。MCP 缺少任一保证、工具不可用或权限被拒绝时停止合并并报告，不得用 gh 或其他通道代替。
6. Actions 运行、job 和日志必须通过 GitHub MCP 核验。需要时确认当前 MCP 已暴露 `actions_list`、`actions_get`、`get_job_logs`；远程 GitHub MCP 可通过 `X-MCP-Toolsets: default,actions` 启用 Actions 工具集。修改 MCP 配置后必须重载会话，未重载的旧工具列表不能代表新配置未生效，也不能作为切换工具通道的理由。当前工具中 `actions_list`/`actions_get` 的 `resource_id` 使用字符串传递，`get_job_logs` 使用数字 `job_id`；参数类型失败先纠正参数，不切换通道。
7. PAT 只保存在仓库外的本机环境变量或密钥注入中，不读取、打印或提交令牌。出现 403 时按实际失败操作核对目标仓库的最小权限：PR 创建、审查和合并通常需要 Pull requests 读写，MCP 提交合并结果通常需要 Contents 读写，检查与运行读取需要 Checks、Commit statuses、Actions 只读，规则与仓库设置读取通常需要 Administration 只读；涉及 `.github/workflows` 变更时按 GitHub 服务端要求补充 Workflows 权限。不得扩大账号权限或改用其他身份绕过。

## 工作方式

- 从 [文档总索引](docs/README.md) 进入，先确认 Stage 和 Phase，不把 Stage 1 的 Phase N 与 Stage 2 的 Phase N 混用。维护当前代码以 Stage 1 有效设计和当前实现为准。Stage 2 的 [设计冻结记录](docs/stage2/records/reviews/20.stage2-design-freeze.md)、[阶段索引](docs/stage2/README.md) 与 [全期联合复审](docs/stage2/records/reviews/21.phase8-implementation-joint-review.md) 为实施入口；文档基线必须先合入实际 main 并核验 CI，用户明确授权开工且满足 [路线图门禁](docs/stage2/00.roadmap.md) 后才可启动产品代码（含 Phase 0）。授权后从 [Phase 0 实施方案](docs/stage2/implementation/00.phase0-repository-restructure.md) 开始，按已确认 Stage 2 设计及实施方案逐切片替换对应基线约束，未替换约束继续有效。
- 预检通过后才开始正式工程实施。单独的预检任务完成即停止，等待独立实施指令；已获明确持续实施授权的任务仍须满足上述启动门禁和每个阶段的交接门禁，不因授权跳过检查。
- 每个切片明确依赖、边界、验收编号和验证命令。发现文档问题先在对应阶段记录原文、复现、影响和最小建议，再按授权修订。Stage 1 实施记录位于 `docs/stage1/records/phaseN/NN.phaseN-record.md`；Stage 2 设计与跨期审查记录归 `docs/stage2/records/reviews/`，实际实施启动后按 `docs/stage2/records/phaseN/NN.phaseN-record.md` 归档。两位 NN 对应 Phase N；未启动的阶段不建立空实施记录。新增文档登记所属 Stage README；共享开发指南位于 `docs/development/`。已冻结方案中的变更按原授权实施（包括 Phase 0 明确许可的破坏性迁移），不因同一已确认决定重复请示；超出冻结公开契约、资源安全、权限、验收标准或范围的变更须先记录影响并取得用户决定。
- Stage 2 按实施方案的 P2-N-XX 切片和 A2-N-XX 验收推进；计划编号不是 GitHub PR 编号。每切片从实际最新 main 核实已合入/未合入状态、前置证据、当前有效路径和锁，记录对应 PR、BASE/HEAD SHA 及测试。不以计划文字、旧候选 CI 或原型替代真实验收；按路线图和切片表核对前置；仅在方案明确允许（如 Phase 4/5 的独立切片）时提前并行，最终阶段放行门禁不变。持续任务恢复先核对实际远端和本地检查点，再继续未完成切片。
- 保持单一实现。修改接口时同步迁移调用方、示例和测试，移除失效路径。不为历史实现增加兼容层，不为未确认需求预建抽象。删除本次范围内的死代码和废弃依赖，先核实动态注册、插件和公开导出。避免无关重构。
- 使用仓库锁定工具与 CI 相同入口。按切片检查格式、静态类型、契约、单元和集成测试、覆盖率及安装边界。正常验证将已审 `BASE_SHA` 同值导出为 `BASE_REF`，拒绝继承的非空 `BASE_PROTO_DIR`；经批准的专项离线比较按 CONTRIBUTING 与对应方案独立执行。异步路径覆盖取消、超时、竞态及清理。禁止降门槛、跳过失败或虚构实测。尚未建立的命令以实施方案为准，落地后更新本文件。
- 保护无关变更。禁止强推、破坏性清理、提交本机身份备忘、私有提示词、凭据和原始现场日志。公开 PR 和日志必须脱敏。

## 工程命令与边界

- 基础同步、构建、静态检查、契约、测试、覆盖率、独立安装及前端检查的可执行入口见 [CONTRIBUTING.md](CONTRIBUTING.md)。按当前切片阅读[工程实现与专项验证参考](docs/development/01.engineering-reference.md)中对应主题及[文档总索引](docs/README.md)内的设计、实施和历史记录，不必将全部阶段细节纳入每次任务。
- 新增或修改的实现约束写入对应现行设计、实施方案和验证入口，并在阶段记录回链，不再累积逐切片过程到本文件。参考内的历史默认值及候选测试摘要不能替代当前设计和新候选验证。
- 工具版本记录在 `toolchain.lock.json`，Python 固定在 `.python-version`，全部 Python 依赖由根 `pyproject.toml` 与 `uv.lock` 锁定。
- 当前 workspace 实际公共包为 `middleware/sdk/`、`middleware/utils/`、`modules/common/behavior_tree/`、`modules/common/runtime/`、`modules/common/spatial/`、`modules/common/contracts/`、`modules/device_manager/contracts/`、`modules/device_manager/bt_nodes/`、`modules/resource_manager/contracts/`、`modules/resource_manager/bt_nodes/`、`modules/task_control/contracts/`、`modules/task_control/tasks/builtin/contracts/`、`applications/inspection/contracts/`、`applications/inspection/server/`、`examples/phase1/contracts/`、`modules/device_manager/devkit/`、`modules/device_manager/server/`、`modules/resource_manager/server/`、`modules/device_manager/adapters/mock/`、`modules/task_control/devkit/`、`modules/task_control/tasks/builtin/plugin/`、`modules/task_control/server/`、`modules/web_gateway/contracts/`、`modules/web_gateway/server/`。`behavior_tree` 只依赖公开 SDK、Protobuf、`py_trees` 与标准库，不依赖业务契约、业务 Core、Mock 或 Web，且 SDK 不依赖它；SDK 只依赖 Zenoh 与 Protobuf，不依赖任何契约、工具或业务包；common contracts 只依赖 Protobuf；device contracts 依赖 common/SDK/Protobuf，resource、task、example contracts 依赖 SDK/Protobuf，builtin-task contracts 依赖 common/Protobuf；web-gateway contracts 依赖 common/device contracts 与 Protobuf，只允许导入 `command_platform.common`、`command_platform.devices` 与自身 `command_platform.web`；inspection contracts 依赖 common/SDK/Protobuf，inspection Server 源码只导入行为树、公开 SDK/契约与 `py_trees`，其发行闭包显式依赖 `command-platform-device-bt-nodes` 提供 Navigate，不得依赖业务 Core、Mock、Web 或工作区源码；设备/资源行为树插件只依赖 behavior-tree、SDK 与各自公开契约，不依赖对应 Core、Mock、其它领域或工作区源码。八个契约项目共享 `command_platform` 命名空间但只能导入各自声明的领域模块，禁止通过共享根获得未声明类型。`runtime` 仅依赖 Python 标准库，不得依赖 workspace 包；action-utils 只依赖公开 SDK；spatial 只依赖 common contracts 与 PyYAML；DevKit 仅依赖 SDK、common/device contracts 与 Protobuf；Device Manager Core 可依赖 SDK、common/device/resource contracts、DevKit、runtime、PyYAML 与 Protobuf，禁止导入具体 Mock；Resource Manager 只依赖 SDK、resource contracts、runtime 与 PyYAML；Mock 只依赖 SDK、common/device contracts、DevKit 与 Protobuf；Task DevKit 只依赖 SDK 与 Protobuf；内置任务插件依赖 Task DevKit、SDK、device contracts 与 builtin-task contracts；Task Control 只依赖 SDK、common/task contracts、Task DevKit、runtime、静态 PyYAML 与 Protobuf，禁止直接导入 builtin plugin 或其他服务实现；`web_gateway` 只可依赖 SDK、common/device/resource/task/builtin-task contracts、按切片接入的 web-gateway contracts、runtime、spatial 与 FastAPI、Pydantic、Uvicorn、`websockets`、PyYAML、Protobuf，禁止导入 example/inspection contracts、action-utils、服务实现或 Task 插件，且不得创建或访问 `ActionClient`；除 Web Gateway 与其契约自身外，其他发行包不得导入 `command_platform.web`。边界由 `scripts/check_import_boundaries.py` 按顶层根与领域模块前缀检查，负例不得删减。
- 本地 Git 为 2.25.1，`pre-commit` 固定在兼容的 4.2.0；不得直接升级到会调用 `git ls-files --deduplicate` 的版本，除非同步升级项目 Git 环境并复验。
- Protobuf 工具链固定 Buf 1.76.0，并通过 `scripts/protoc` 调用锁定 `grpcio-tools==1.86.1` 内置 libprotoc 35.1；不得依赖 CI 宿主上的任意 `protoc` 版本。`buf.yaml` 的命名与目录例外只用于冻结契约名和 Python 包布局，不得继续扩大。
- `*_pb2.py` 与 `*_pb2.pyi` 是 Buf 调标准生成器的产物，禁止手改或交给 Ruff 重排；Pyright 使用其中存根校验调用方，覆盖率不统计生成物。`scripts/check_protos.py` 负责 Buf lint、临时目录生成一致性、按 module 的 Buf breaking 与自定义 Action 选项兼容检查，并同时核对当前 10 个 Buf 模块中的 SDK、八个契约域与 Mock 专属契约生成物；首次引入的新 module 在基线尚无同目录时只跳过 breaking，进入基线后必须严格比较。Buf `FILE` 规则不会单独捕获 MethodOptions 值变化，故必须保留该自定义检查。首个契约提交前使用 `tests/fixtures/proto/phase1-initial` 作为固定基线，之后对比目标分支。
- `coverage-policy.json` 与 `scripts/check_coverage.py` 强制 SDK、runtime_support、action_utils、spatial、契约手写绑定、device_bt_nodes、resource_bt_nodes 与 inspection_server 行 ≥90%/分支 ≥85%，状态机、抢占协调与 with_resource_lifecycle 模块各 ≥95%/≥95%，变更可执行行 ≥90%。缺报告、零语句或零测试不得通过；分支覆盖率必须由 JSON 中的分支出口单独判定，不能用行覆盖率替代。状态机或抢占模块落地时，必须把对应 scope 的 `required` 改为 `true`。`device_devkit`、`device_manager`、`mock_adapter`、`resource_manager`、`task_devkit`、`builtin_tasks`、`task_control`、`web_gateway` 按独立 scope 报告行/分支覆盖率，当前不额外设最低百分比，但仍受变更可执行行 ≥90% 约束。 `web/` 前端由 Vitest 强制行/语句/函数 ≥90%、分支 ≥85%，并以 `web/coverage/coverage-summary.json` 与 JUnit 留存报告。
- pytest 夹具 `isolated_router` 每轮使用临时回环端口、独立 Compose 项目或本地 `zenohd` 进程，并通过 TCP 就绪探测和上下文收尾清理；`isolated_client` 与 `isolated_server` 启动独立 worker 进程，通过显式就绪文件连接该 Router，并在退出时要求正常终止；`manual_clock`、`ControllableSleep` 与 `execution_barrier` 用于可控时钟和确定性时序，禁止用 sleep 猜测竞争次序。CI 无本地二进制的环境默认走 `ROUTER_BACKEND=compose`。
- `tests/support` 会进入子进程覆盖率的 `PYTHONPATH`，其中不得放置名为 `coverage.py`（或会遮蔽第三方包顶级的同名模块）；覆盖率辅助模块使用 `coverage_gate.py` 等不冲突名称。
- 隔离 Router 使用 `infra/router/compose.yaml` 与同目录的 `router.json5`，仅绑定宿主机回环地址。测试只能使用隔离端口、临时配置和测试身份，不接触用户现有服务。
- SDK 的公共通信与资源生命周期语义由对应正式设计约束，禁止私有 Goal 表复制、自动重发写请求、无界积压或绕过业务资源/取消规则。修改公共接口须同步契约、调用方及测试。
- 业务进程的资源、任务、设备与 Gateway 职责保持隔离；禁止为测试引入生产调试写入口、故障开关或跨包访问私有实现。站点身份、授权和正常停站约束不得因工程便利而放宽。

## PR 与交接

- 仅明确授权的空仓文档基线允许直推 main。后续从最新 origin/main 创建短分支，每个切片默认一个 PR。只暂存本次路径，检查完整差异和 git diff --cached --check，先自测、自审再提交。
- 提交后重新读取实际 PR 差异，逐项核对验收、风险和测试。以 COMMENT 记录所审 SHA 和结论。同账号自审不能替代规定的独立批准。修复后重新审查。`chatgpt-codex-connector[bot]` 等自动 Codex 审查评论可能因额度或服务状态失败，不属于仓库必需检查或正式审批；应以 MCP 返回的 check runs、review threads、分支规则和实际审批为准。
- 合并前复核目标、base、head、审批、讨论、冲突与预期检查。仅合并获授权且实际通过的 PR。基线或 head 改变后重新验证。禁止管理员绕过。合并后通过 MCP 回读 merge SHA、单父、合并参数和 `main` push CI，并用 SSH fetch 核对 merge tree 与已审 head tree、共同父版本及 `origin/main` 包含关系，再快进同步本地 `main`。PR 检查绿色不能代替 `main` 合并后检查。
- Squash 合并后源分支通常不再是 `main` 的祖先。只有确认为同一 fork/仓库、对应 PR 已精确合并、源 head 无追加提交且 squash tree 已完整进入 `main` 后，才可删除源分支：先通过 SSH 删除远端分支，再 prune 并删除本地分支，保留 `main`。不得删除来源不明或未确认合并的分支。
- Stage 2 最终放行按 [Phase 8 方案](docs/stage2/implementation/08.phase8-reliability-and-delivery.md)；保留上游编号及仍有效行为的复验，已正式替换的旧目录/协议只记录对应关系，不为历史测试复活旧代码。主候选、派生证据、缺材料和可选未执行项分开，正式 PASS 需实际合入、核实最终 main CI 与制品来源。
- 阶段记录保留失败、修正与证据。预检和持续实施的本地检查点必须放在真实 Git 公共目录的 `command-platform/` 下，不纳入版本库。兼容旧 Git 时用 `git rev-parse --git-common-dir` 并对相对路径相对仓库根解析，禁止假设 `--path-format=absolute` 可用；写入后核对路径确在 Git 元数据目录，且 `git status --porcelain` 不为状态文件产生未跟踪项。恢复时核验远端实际状态，区分已合并、自动验证通过和现场验收通过。
